"""Online music info.

* MusicBrainz: matches albums (and loose, untagged songs) to official releases for proper titles,
  track numbers, artists, original release year, release type, label, genre and sort names.
* Cover Art Archive: album artwork when a folder/file has none.
* Wikidata + Wikipedia: artist photo and short bio.
* AcoustID (optional, needs ACOUSTID_API_KEY + fpcalc): identifies untagged files by their sound.

Nothing is written to your music files; results are stored in the database and survive re-scans.
"""
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from collections import Counter
from difflib import SequenceMatcher
from urllib.parse import quote

import httpx

from . import cleanup, config, db, filenames, ratelimit, scanner, sources

log = logging.getLogger("waveshelf.metadata")

MB_ROOT = "https://musicbrainz.org/ws/2"
UA = {"User-Agent": "Waveshelf/1.1 ( https://github.com/zacadieux/Waveshelf )", "Accept": "application/json"}
VARIOUS_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"
UNKNOWN_ARTISTS = {"", "unknown artist", "unknown", "various", "various artists", "va", "artist"}
RETRY_AFTER_DAYS = 30
MATCHER_VERSION = "3"  # bump to retry everything not found after matching improves
FPCALC = shutil.which("fpcalc")

status = {"running": False, "phase": "", "current": "", "processed": 0, "matched": 0, "not_found": 0,
          "started": None, "finished": None, "last_error": None}

_client = None
_client_lock = threading.Lock()
_wake = threading.Event()
_run_lock = threading.Lock()
PRIMARY = "musicbrainz.org"  # the main source: worth waiting for; other sources are skipped while busy
_skips = threading.local()   # set when a busy source was skipped while looking up the current item


class Offline(Exception):
    """Network unreachable: stop this run, keep items pending."""


class Throttled(Exception):
    """A service asked us to slow down and kept doing so: pause this run, keep items pending, retry later."""


# ------------------------------------------------------------------ http
def client() -> httpx.Client:
    global _client
    with _client_lock:
        if _client is None:
            _client = httpx.Client(headers=UA, timeout=30, follow_redirects=True)
        return _client


class SourceBusy(Exception):
    """A fallback source is resting or at its hourly cap: the caller moves on to the next source."""


def _throttle(host: str):
    """Wait for this source's next free slot (see ratelimit.py). The main source (MusicBrainz) is waited for
    up to 90 s; other sources raise SourceBusy after 20 s so the next source is tried instead."""
    primary = ratelimit._key(host) == PRIMARY
    try:
        ratelimit.acquire(host, max_wait=90 if primary else 20)
    except ratelimit.Busy as exc:
        if primary:
            raise Throttled(str(exc))
        _skips.count = getattr(_skips, "count", 0) + 1
        raise SourceBusy(str(exc))


def _retry_after(r: httpx.Response) -> float | None:
    try:
        return float(r.headers.get("retry-after", "") or 0) or None
    except ValueError:
        return None


def http_get(url: str, params=None, *, raw=False):
    host = httpx.URL(url).host
    last = ""
    for attempt in range(3):
        _throttle(host)
        try:
            r = client().get(url, params=params)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError) as exc:
            raise Offline(str(exc))
        except httpx.TransportError as exc:
            last = str(exc)
            time.sleep(3 * (attempt + 1))
            continue
        if ratelimit.is_slow_down(host, r.status_code):
            last = f"HTTP {r.status_code}: " + " ".join(r.text.split())[:160]
            rest = ratelimit.slowed_down(host, _retry_after(r), f"HTTP {r.status_code}")
            log.info("%s asked us to slow down (%s); resting it for %s", host, last, ratelimit.fmt_wait(rest))
            continue  # the next _throttle waits (main source) or moves on to another source
        if r.status_code >= 500:
            last = f"HTTP {r.status_code}"
            time.sleep(3 * (attempt + 1))
            continue
        ratelimit.ok(host)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.content if raw else r.json()
    if ratelimit._key(host) == PRIMARY:
        raise Throttled(f"{host} is busy and asked Waveshelf to slow down ({last or 'no details'})")
    raise SourceBusy(f"{ratelimit.name_of(host)} isn't answering properly right now ({last or 'no details'})")


def mb(path: str, **params):
    params["fmt"] = "json"
    return http_get(MB_ROOT + path, params)


# ------------------------------------------------------------------ text helpers
_EDITION = re.compile(r"[\(\[][^\)\]]*(remaster|deluxe|edition|version|bonus|explicit|expanded|anniversary|mono|stereo|"
                      r"disc|cd ?\d)[^\)\]]*[\)\]]", re.I)


def norm(text: str | None) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    text = _EDITION.sub(" ", text)
    text = text.replace("&", " and ").replace("+", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return re.sub(r"^(the|a|an) ", "", text)


def sim(a, b) -> float:
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def lucene(text: str) -> str:
    return '"' + re.sub(r'([\\"])', r"\\\1", text or "") + '"'


def credit_name(credit) -> str:
    return "".join((c.get("name") or c.get("artist", {}).get("name", "")) + (c.get("joinphrase") or "")
                   for c in credit or []).strip()


def artist_sim(name, credit) -> float:
    """Compare a tag artist with a credit, also against each credited artist ("X feat. Y" still matches X)."""
    scores = [sim(name, credit_name(credit))]
    scores += [sim(name, c.get("name") or c.get("artist", {}).get("name")) for c in credit or []]
    return max(scores)


def year_of(date: str | None):
    return int(date[:4]) if date and len(date) >= 4 and date[:4].isdigit() else None


def dur_score(local, remote) -> float:
    if not local or not remote:
        return 0.5
    return max(0.0, 1 - abs(local - remote) / 15)


def _genre(genres) -> str | None:
    genres = sorted((g for g in genres or [] if g.get("name")), key=lambda g: -(g.get("count") or 0))
    if not genres:
        return None
    name = genres[0]["name"].strip()
    if any(ch.isupper() for ch in name):  # already cased by the source ("Rap/Hip Hop", "R&B")
        return name
    return re.sub(r"[a-z]+", lambda m: m.group(0).capitalize(), name)  # MusicBrainz: "hip hop" -> "Hip Hop"


def _is_unknown(name) -> bool:
    return (name or "").strip().lower() in UNKNOWN_ARTISTS


# ------------------------------------------------------------------ MusicBrainz helpers
def search_releases(title: str, artist: str | None, limit=15) -> list:
    query = f"release:{lucene(title)}"
    if artist and not _is_unknown(artist):
        query += f" AND artist:{lucene(artist)}"
    elif artist and artist.lower() in ("various artists", "various"):
        query += f" AND artist:{lucene('Various Artists')}"
    data = mb("/release", query=query, limit=limit) or {}
    return data.get("releases", [])


def fetch_release(release_id: str):
    if sources.source_of(release_id) != "musicbrainz":
        return sources.get_album(release_id)
    rel = mb(f"/release/{release_id}", inc="recordings+artist-credits+release-groups+labels+genres")
    if rel and not rel.get("genres") and rel.get("release-group", {}).get("id"):
        rg = mb(f"/release-group/{rel['release-group']['id']}", inc="genres") or {}
        rel["genres"] = rg.get("genres") or []
    return rel


def score_release(rel: dict, title: str, artist: str, n_tracks: int, year) -> float:
    t = sim(rel.get("title"), title)
    rel_artist = credit_name(rel.get("artist-credit"))
    if _is_unknown(artist) and (artist or "").lower() not in ("various artists", "various"):
        a = 0.5
    elif (artist or "").lower() in ("various artists", "various"):
        a = 1.0 if rel_artist.lower() == "various artists" else 0.6
    else:
        a = artist_sim(artist, rel.get("artist-credit"))
    tc = rel.get("track-count") or sum(m.get("track-count", 0) for m in rel.get("media", [])) or 0
    if not tc:
        c = 0.75  # unknown until the full album is fetched; the track check decides
    elif tc == n_tracks:
        c = 1.0
    elif tc and n_tracks < tc and n_tracks >= tc * 0.5:
        c = 0.8  # partial album
    else:
        c = max(0.0, 1 - abs(tc - n_tracks) / max(tc, n_tracks, 1))
    y = 0.5 if not year else (1.0 if (rel.get("date") or "").startswith(str(year)) else 0.4)
    s = 0.35 * t + 0.3 * a + 0.2 * c + 0.05 * y + 0.1 * (rel.get("score", 0) / 100)
    if rel.get("status") == "Official":
        s += 0.02
    if rel.get("country") in ("US", "XW", "GB", "XE"):
        s += 0.01
    return s


def release_tracks(rel: dict) -> list:
    out = []
    for medium in rel.get("media", []):
        for t in medium.get("tracks", []) or []:
            rec = t.get("recording") or {}
            length = t.get("length") or rec.get("length")
            out.append({"disc": medium.get("position") or 1, "no": t.get("position"), "title": t.get("title") or rec.get("title"),
                        "length": length / 1000 if length else None, "rec": rec.get("id"),
                        "credit": t.get("artist-credit") or rec.get("artist-credit") or rel.get("artist-credit")})
    return out


def map_tracks(local: list, rel: dict) -> dict:
    """Match local track rows to release tracks. Returns {local_track_id: release_track}."""
    remote = release_tracks(rel)
    pairs = []
    for lt in local:
        names = {lt["tag_title"] or "", lt["title"] or "", cleanup.without_parens(lt["title"] or "")} - {""}
        for i, rt in enumerate(remote):
            if lt["tag_mb_track_id"] and lt["tag_mb_track_id"] == rt["rec"]:
                pairs.append((3.0, lt["id"], i))
                continue
            pos = 1.0 if lt["tag_track_no"] == rt["no"] and (lt["tag_disc_no"] or 1) == rt["disc"] else 0.0
            title_s = max(sim(n, rt["title"]) for n in names) if names else 0.0
            d = dur_score(lt["duration"], rt["length"])
            score = 0.55 * title_s + 0.25 * d + 0.2 * pos
            if pos and d > 0.8 and title_s < 0.55:  # untitled files with correct numbering
                score = max(score, 0.6)
            pairs.append((score, lt["id"], i))
    pairs.sort(reverse=True)
    used_l, used_r, out = set(), set(), {}
    for score, lid, ri in pairs:
        if score < 0.55 or lid in used_l or ri in used_r:
            continue
        used_l.add(lid)
        used_r.add(ri)
        out[lid] = remote[ri]
    return out


def pick_release_for_recording(rec: dict) -> str | None:
    best, best_key = None, None
    for rel in rec.get("releases", []) or []:
        rg = rel.get("release-group") or {}
        s = 0.0
        if rel.get("status") == "Official":
            s += 2
        if rg.get("primary-type") == "Album":
            s += 2
        elif rg.get("primary-type") in ("Single", "EP"):
            s += 1
        s -= 1.5 * len(rg.get("secondary-types") or [])
        key = (s, -int((rel.get("date") or "9999")[:4] or 9999) if (rel.get("date") or "")[:4].isdigit() else -9999)
        if best_key is None or key > best_key:
            best, best_key = rel.get("id"), key
    return best


# ------------------------------------------------------------------ DB updates
def artist_from_credit(conn, credit) -> int:
    name = credit_name(credit) or "Unknown Artist"
    first = (credit or [{}])[0].get("artist", {}) if credit else {}
    single = len(credit or []) == 1
    if single:
        name = first.get("name") or name
        mbid = first.get("id")
        sort = first.get("sort-name") or db.sort_key_text(name)
    else:
        mbid = None
        first_name = credit[0].get("name") or first.get("name", "")
        sort = (first.get("sort-name") or first_name) + name[len(first_name):] if credit else name
    row = None
    if mbid:
        row = conn.execute("SELECT id, sort_name FROM artists WHERE mbid=?", (mbid,)).fetchone()
    if not row:
        row = conn.execute("SELECT id, sort_name FROM artists WHERE name=?", (name,)).fetchone()
        if row:
            conn.execute("UPDATE artists SET mbid=COALESCE(mbid, ?), sort_name=? WHERE id=?", (mbid, sort, row["id"]))
    if row:
        return row["id"]
    return conn.execute("INSERT INTO artists(name, sort_name, mbid) VALUES(?,?,?)", (name, sort, mbid)).lastrowid


def _release_fields(rel: dict) -> dict:
    rg = rel.get("release-group") or {}
    label = None
    for li in rel.get("label-info") or []:
        nm = (li.get("label") or {}).get("name")
        if nm and nm.lower() != "[no label]":
            label = nm
            break
    return {
        "title": rel.get("title"),
        "year": year_of(rg.get("first-release-date")) or year_of(rel.get("date")),
        "release_date": rg.get("first-release-date") or rel.get("date"),
        "release_type": rg.get("primary-type"),
        "secondary_types": ", ".join(rg.get("secondary-types") or []) or None,
        "label": label,
        "genre": _genre(rel.get("genres")),
        "mb_release_id": rel.get("id"),
        "mb_release_group_id": rg.get("id"),
    }


def _write_album(conn, album_id: int, rel: dict, score: float, state: str) -> int:
    """Copy release info onto an album row (merging into an album already matched to the same release)."""
    f = _release_fields(rel)
    other = conn.execute("SELECT id, cover_path FROM albums WHERE mb_release_id=? AND id<>?",
                         (f["mb_release_id"], album_id)).fetchone()
    if other:
        mine = conn.execute("SELECT cover_path FROM albums WHERE id=?", (album_id,)).fetchone()
        if not other["cover_path"] and mine and mine["cover_path"]:
            conn.execute("UPDATE albums SET cover_path=?, cover_source='file' WHERE id=?", (mine["cover_path"], other["id"]))
        conn.execute("UPDATE tracks SET album_id=? WHERE album_id=?", (other["id"], album_id))
        conn.execute("UPDATE album_keys SET album_id=? WHERE album_id=?", (other["id"], album_id))
        conn.execute("DELETE FROM albums WHERE id=?", (album_id,))
        album_id = other["id"]
    artist_id = artist_from_credit(conn, rel.get("artist-credit"))
    conn.execute("UPDATE albums SET title=?, sort_title=?, artist_id=?, year=COALESCE(?, year), release_date=?, release_type=?,"
                 " secondary_types=?, label=?, genre=COALESCE(?, genre), mb_release_id=?, mb_release_group_id=?, mb_status=?,"
                 " mb_checked=?, mb_score=? WHERE id=?",
                 (f["title"], db.sort_key_text(f["title"]), artist_id, f["year"], f["release_date"], f["release_type"],
                  f["secondary_types"], f["label"], f["genre"], f["mb_release_id"], f["mb_release_group_id"], state,
                  int(time.time()), round(score, 3), album_id))
    return album_id


def _write_track(conn, track_id: int, album_id: int, rt: dict, rel: dict):
    from . import edits
    if edits.has(conn, track_id):
        return  # details edited by hand: keep them
    f = _release_fields(rel)
    credit = rt["credit"] or []
    # "A feat. B & C": the song belongs to A; the full credit is shown as text.
    artist_id = artist_from_credit(conn, credit[:1] if len(credit) > 1 else credit)
    full_credit = credit_name(credit) if len(credit) > 1 else None
    conn.execute("UPDATE tracks SET album_id=?, title=?, artist_id=?, artist_credit=?, track_no=?, disc_no=?,"
                 " year=COALESCE(?, year), genre=COALESCE(?, genre), mb_recording_id=?, mb_status='matched' WHERE id=?",
                 (album_id, rt["title"], artist_id, full_credit, rt["no"], rt["disc"], f["year"], f["genre"], rt["rec"], track_id))


def _repoint_keys(conn, raw_names: set, album_id: int):
    """Point raw tag artist names at the matched artist rows so later scans use the proper names."""
    targets = [dict(r) for r in conn.execute(
        "SELECT DISTINCT a.id, a.name FROM artists a WHERE a.id IN (SELECT artist_id FROM tracks WHERE album_id=?) "
        "OR a.id=(SELECT artist_id FROM albums WHERE id=?)", (album_id, album_id))]
    for raw in raw_names:
        if not raw:
            continue
        best = max(targets, key=lambda t: sim(raw, t["name"]), default=None)
        if best and sim(raw, best["name"]) >= 0.9:
            conn.execute("INSERT INTO artist_keys(name, artist_id) VALUES(?,?) "
                         "ON CONFLICT(name) DO UPDATE SET artist_id=excluded.artist_id", (raw, best["id"]))


def _cleanup(conn):
    conn.execute("DELETE FROM albums WHERE id NOT IN (SELECT DISTINCT album_id FROM tracks)")
    conn.execute("DELETE FROM artists WHERE id NOT IN (SELECT artist_id FROM tracks) "
                 "AND id NOT IN (SELECT artist_id FROM albums)")


def fetch_cover(album_id: int, rel: dict, force=False):
    """Download artwork for a matched album (when it has none, or when asked to replace it)."""
    if config.FETCH_COVERS == "never":
        return
    with db.session() as conn:
        row = conn.execute("SELECT cover_path, cover_source FROM albums WHERE id=?", (album_id,)).fetchone()
    if not row:
        return
    has = row["cover_path"] and os.path.exists(row["cover_path"])
    replace_ok = row["cover_source"] != "file" or config.FETCH_COVERS == "always"
    if has and not (force and replace_ok) and not (config.FETCH_COVERS == "always" and row["cover_source"] != "online"):
        return
    data = None
    group_id = (rel.get("release-group") or {}).get("id")
    if sources.source_of(rel["id"]) == "musicbrainz":
        urls = [f"https://coverartarchive.org/release/{rel['id']}/front-500",
                f"https://coverartarchive.org/release-group/{group_id}/front-500" if group_id else None]
    else:
        urls = [rel.get("_cover_url")]
    for url in urls:
        if not url:
            continue
        try:
            data = http_get(url, raw=True)
        except (Offline, Throttled):
            raise
        except Exception as exc:
            log.debug("Cover fetch failed %s: %s", url, exc)
        if data:
            break
    if data:
        path = scanner._save_cover(album_id, data)
        with db.session() as conn:
            conn.execute("UPDATE albums SET cover_path=?, cover_source='online' WHERE id=?", (path, album_id))


def _best_from_other_sources(title: str, artist: str, exclude: str) -> dict | None:
    """Find the same album on Deezer / Apple Music / YouTube Music (strict title + artist match)."""
    for src in sources.enabled():
        if src in ("musicbrainz", exclude):
            continue
        try:
            for cand in sources.SEARCH_ALBUMS[src](title, artist)[:5]:
                if sim(cand.get("title"), title) >= 0.9 and artist_sim(artist, cand.get("artist-credit")) >= 0.85:
                    return cand
        except (Offline, Throttled):
            raise
        except Exception as exc:
            log.info("%s search failed: %s", src, exc)
    return None


def fill_gaps(album_id: int):
    """After a match: if there's still no artwork or genre, borrow them from another source."""
    with db.session() as conn:
        al = conn.execute("SELECT al.title, al.genre, al.cover_path, al.mb_release_id, a.name AS artist FROM albums al "
                          "JOIN artists a ON a.id=al.artist_id WHERE al.id=?", (album_id,)).fetchone()
    if not al:
        return
    need_cover = config.FETCH_COVERS != "never" and not (al["cover_path"] and os.path.exists(al["cover_path"]))
    if not (need_cover or not al["genre"]):
        return
    cand = _best_from_other_sources(al["title"], al["artist"], sources.source_of(al["mb_release_id"]))
    if not cand:
        return
    if need_cover and cand.get("_cover_url"):
        fetch_cover(album_id, {"id": cand["id"], "_cover_url": cand["_cover_url"]})
    if not al["genre"] and not cand["id"].startswith("ytm:"):  # YouTube Music has no genres
        full = sources.get_album(cand["id"])
        genre = _genre((full or {}).get("genres"))
        if genre:
            with db.session() as conn:
                conn.execute("UPDATE albums SET genre=? WHERE id=?", (genre, album_id))
                conn.execute("UPDATE tracks SET genre=? WHERE album_id=? AND genre IS NULL", (genre, album_id))


# ------------------------------------------------------------------ album lookup
def _album_rows(conn, album_id):
    al = conn.execute("SELECT al.*, a.name AS artist_name FROM albums al JOIN artists a ON a.id=al.artist_id "
                      "WHERE al.id=?", (album_id,)).fetchone()
    tracks = [dict(r) for r in conn.execute("SELECT * FROM tracks WHERE album_id=?", (album_id,))]
    return (dict(al) if al else None), tracks


def _most_common(values):
    values = [v for v in values if v]
    return Counter(values).most_common(1)[0][0] if values else None


def apply_release(album_id: int, rel: dict, tracks: list, score: float, state="matched", force_cover=False) -> int:
    mapping = map_tracks(tracks, rel)
    raw_names = {t["tag_artist"] for t in tracks} | {t["tag_albumartist"] for t in tracks}
    with db.session() as conn:
        old_artist = conn.execute("SELECT a.name FROM albums al JOIN artists a ON a.id=al.artist_id WHERE al.id=?",
                                  (album_id,)).fetchone()
        if old_artist:
            raw_names.add(old_artist["name"])
        album_id = _write_album(conn, album_id, rel, score, state)
        for tid, rt in mapping.items():
            _write_track(conn, tid, album_id, rt, rel)
        for t in tracks:
            if t["id"] not in mapping:
                conn.execute("UPDATE tracks SET mb_status='unmatched' WHERE id=?", (t["id"],))
        _repoint_keys(conn, raw_names, album_id)
        _cleanup(conn)
    fetch_cover(album_id, rel, force=force_cover)
    process_gaps(album_id)
    return album_id


def _pick_release(candidates: list, tracks: list, title, artist, year):
    """Best search hit whose track list really matches the files; (release, score) or (None, 0)."""
    scored = sorted(((score_release(c, title, artist, len(tracks), year), c) for c in candidates), key=lambda x: -x[0])
    for sc, cand in scored[:3]:
        if sc < 0.72 or sim(cand.get("title"), title) < 0.6:
            break
        full = fetch_release(cand["id"])
        if not full:
            continue
        if len(map_tracks(tracks, full)) >= max(1, math.ceil(len(tracks) * 0.6)):
            return full, sc
    return None, 0.0


def process_album(album_id: int) -> str:
    with db.session() as conn:
        al, tracks = _album_rows(conn, album_id)
    if not al or not tracks:
        return "gone"
    status["current"] = f"{al['artist_name']} – {al['title']}"
    rel, score = None, 0.0
    known = al["mb_release_id"] or _most_common(t["tag_mb_album_id"] for t in tracks)
    if known:
        rel, score = fetch_release(known), 1.0
    if rel is None:
        title = _most_common(t["tag_album"] for t in tracks) or al["title"]
        artist = _most_common(t["tag_albumartist"] for t in tracks) or al["artist_name"]
        if artist and _is_unknown(artist) and artist.lower() not in ("various artists", "various"):
            artist = _most_common(t["tag_artist"] for t in tracks if not _is_unknown(t["tag_artist"])) or artist
        from_folder = all(t["album_from_folder"] for t in tracks)
        if cleanup.is_generic_album(title):  # "music", "Downloads"…: not a real album
            with db.session() as conn:
                conn.execute("UPDATE albums SET mb_status='not_found', mb_checked=? WHERE id=?", (int(time.time()), album_id))
            return "not_found"
        year = _most_common(t["tag_year"] for t in tracks)
        if not (from_folder and _is_unknown(artist)):
            for src in sources.enabled():
                try:
                    found = (search_releases(title, artist) if src == "musicbrainz"
                             else sources.SEARCH_ALBUMS[src](title, None if _is_unknown(artist) else artist))
                except (Offline, Throttled):
                    raise
                except Exception as exc:
                    log.info("%s search failed for %s: %s", src, title, exc)
                    continue
                rel, score = _pick_release(found, tracks, title, artist, year)
                if rel:
                    break
    if rel is None:
        with db.session() as conn:
            conn.execute("UPDATE albums SET mb_status='not_found', mb_checked=? WHERE id=?", (int(time.time()), album_id))
        return "not_found"
    apply_release(album_id, rel, tracks, score)
    return "matched"


# ------------------------------------------------------------------ single-song lookup
_NUM_PREFIX = re.compile(r"^\s*(\d{1,2}[-.]\s*)?\d{1,3}\s*[-._)]?\s+")


def _root_for(path: str) -> str | None:
    for root in config.MUSIC_DIRS:
        root = os.path.abspath(root)
        if os.path.abspath(path).startswith(root + os.sep):
            return root
    return None


def _youtube_title(video_id: str) -> tuple[str, str] | None:
    """Video title + channel for a YouTube id found in a file name (oEmbed: public, no key)."""
    try:
        data = http_get("https://www.youtube.com/oembed",
                        {"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"}) or {}
    except (Offline, Throttled):
        raise
    except Exception:
        return None
    channel = re.sub(r"\s*(?:-\s*Topic|VEVO|Official(?: Channel| Music)?|Music)\s*$", "", data.get("author_name") or "",
                     flags=re.I).strip()
    return (data.get("title") or "", channel) if data.get("title") else None


def song_readings(track: dict) -> list[tuple[str, str | None]]:
    """Possible (title, artist) for a file, most likely first: tags, YouTube title, then file name and folders."""
    stem = os.path.splitext(os.path.basename(track["path"]))[0]
    tag_artist = None if _is_unknown(track["tag_artist"]) else track["tag_artist"]
    readings = []
    tag_title = track["tag_title"]
    if tag_title and not filenames.is_junk_title(tag_title, stem):
        title, credit = cleanup.clean_title(tag_title, tag_artist)
        readings.append((title, credit or tag_artist))
    parsed = filenames.parse_path(track["path"], _root_for(track["path"]), False, tag_artist)
    video_id = next((r["video_id"] for r in parsed if r.get("video_id")), None)
    if video_id:
        yt = _youtube_title(video_id)
        if yt:
            title, credit = cleanup.clean_title(yt[0], tag_artist or yt[1] or None)
            readings.insert(0 if not readings else 1, (title, credit or tag_artist or yt[1] or None))
    readings += [(r["title"], r["artist"] or tag_artist) for r in parsed]
    out = []
    for title, artist in readings:
        if title and not filenames.is_junk_title(title) and (title, artist) not in out:
            out.append((title, artist))
    return out


def guess_song(track: dict):
    """Most likely (title, credit) for a file."""
    readings = song_readings(track)
    return readings[0] if readings else (os.path.splitext(os.path.basename(track["path"]))[0], None)


def _artist_queries(credit: str | None) -> list[str]:
    """Search with the lead credit first ('Joyner Lucas & Lil Baby'), then just the main artist."""
    out = []
    for a in (cleanup.lead_credit(credit), cleanup.primary_artist(credit)):
        if a and a not in out:
            out.append(a)
    return out


def _song_score(title, credit, duration, cand_title, cand_artist_credit_or_name, cand_length):
    t = max(sim(title, cand_title), sim(cleanup.without_parens(title), cleanup.without_parens(cand_title or "")))
    if isinstance(cand_artist_credit_or_name, list):
        a = max(artist_sim(q, cand_artist_credit_or_name) for q in [credit] + _artist_queries(credit))
    else:
        name = cand_artist_credit_or_name or ""
        a = max(sim(q, n) for q in [credit] + _artist_queries(credit) for n in {name, cleanup.primary_artist(name) or name})
    return 0.5 * t + 0.35 * a + 0.15 * dur_score(duration, cand_length)


def acoustid_recording(path: str, duration) -> str | None:
    if not (config.ACOUSTID_API_KEY and FPCALC):
        return None
    try:
        out = subprocess.run([FPCALC, "-json", "-length", "120", path], capture_output=True, timeout=60, text=True)
        fp = json.loads(out.stdout)
    except Exception as exc:
        log.debug("fpcalc failed for %s: %s", path, exc)
        return None
    _throttle("api.acoustid.org")
    try:
        r = client().post("https://api.acoustid.org/v2/lookup", data={
            "client": config.ACOUSTID_API_KEY, "duration": int(fp["duration"]), "fingerprint": fp["fingerprint"],
            "meta": "recordings"})
        data = r.json()
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise Offline(str(exc))
    if data.get("status") != "ok":
        status["last_error"] = f"AcoustID: {data.get('error', {}).get('message', 'lookup failed')}"
        return None
    for res in sorted(data.get("results", []), key=lambda r: -r.get("score", 0)):
        if res.get("score", 0) < 0.85:
            break
        recs = res.get("recordings") or []
        recs.sort(key=lambda r: abs((r.get("duration") or 0) - (duration or 0)))
        if recs:
            return recs[0]["id"]
    return None


def _song_from_other_sources(title, artist, duration):
    for src in sources.enabled():
        if src == "musicbrainz":
            continue
        best, best_s = None, 0.0
        for query_artist in _artist_queries(artist):
            try:
                hits = sources.SEARCH_TRACKS[src](cleanup.without_parens(title), query_artist)
            except (Offline, Throttled):
                raise
            except Exception as exc:
                log.info("%s song search failed: %s", src, exc)
                break
            for h in hits:
                s = _song_score(title, artist, duration, h["title"], h["artist"], h.get("length"))
                if s > best_s:
                    best, best_s = h, s
            if best_s >= 0.8:
                break
        if not best or best_s < 0.8:
            continue
        rel = fetch_release(best["album_id"])
        if not rel:
            continue
        tracks = release_tracks(rel)
        rt = next((x for x in tracks if x["rec"] == best["id"]), None) or max(
            tracks, key=lambda x: sim(x["title"], best["title"]), default=None)
        if rt and max(sim(rt["title"], title), sim(cleanup.without_parens(rt["title"]), cleanup.without_parens(title))) >= 0.7:
            return rel, rt
    return None, None


def _mb_recording(title: str, artist: str, duration) -> str | None:
    for query_artist in _artist_queries(artist):
        res = mb("/recording", query=f"recording:{lucene(cleanup.without_parens(title))} AND artist:{lucene(query_artist)}",
                 limit=10) or {}
        best, best_s = None, 0.0
        for r in res.get("recordings", []):
            s = _song_score(title, artist, duration, r.get("title"), r.get("artist-credit"),
                            (r.get("length") or 0) / 1000 or None)
            if s > best_s:
                best, best_s = r, s
        if best and best_s >= 0.8:
            return best["id"]
    return None


def _mb_recording_by_title(title: str, duration) -> str | None:
    """No artist known: accept only an exact title whose length matches within 2.5 s, from a single artist."""
    if not duration or len(cleanup.without_parens(title)) < 3:
        return None
    res = mb("/recording", query=f"recording:{lucene(cleanup.without_parens(title))}", limit=25) or {}
    fits = [r for r in res.get("recordings", [])
            if sim(title, r.get("title")) >= 0.95 and r.get("length") and abs(r["length"] / 1000 - duration) <= 2.5]
    artists = {norm(credit_name(r.get("artist-credit"))) for r in fits}
    if len(artists) == 1:
        return max(fits, key=lambda r: r.get("score", 0))["id"]
    return None


def process_track(track_id: int) -> str:
    with db.session() as conn:
        row = conn.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()
    if not row:
        return "gone"
    t = dict(row)
    readings = song_readings(t)  # [(title, credit)], most likely first
    title, artist = readings[0] if readings else (os.path.basename(t["path"]), None)
    status["current"] = f"{artist or '?'} – {title}"
    rec_id = t["tag_mb_track_id"] or acoustid_recording(t["path"], t["duration"])
    use_mb = "musicbrainz" in sources.enabled()
    if not rec_id and use_mb:
        for r_title, r_artist in readings:
            if r_artist:
                rec_id = _mb_recording(r_title, r_artist, t["duration"])
                if rec_id:
                    title, artist = r_title, r_artist
                    break
    rec = None
    if rec_id:
        rec = mb(f"/recording/{rec_id}", inc="releases+release-groups+artist-credits")
    rel_id = pick_release_for_recording(rec) if rec else None
    rel = fetch_release(rel_id) if rel_id else None
    rt = None
    if rel:
        tracks = release_tracks(rel)
        rt = next((x for x in tracks if x["rec"] == rec["id"]), None) or max(
            tracks, key=lambda x: sim(x["title"], rec.get("title")), default=None)
    if not rt:
        for r_title, r_artist in readings:
            if r_artist:
                rel, rt = _song_from_other_sources(r_title, r_artist, t["duration"])
                if rt:
                    break
    if not rt and use_mb and (_is_unknown(t["tag_artist"]) or not t["tag_artist"]):
        # No artist we trust: strict match on exact title + length, accepted only if one artist fits.
        rec_id = None
        for r_title in dict.fromkeys(r for r, _ in readings[:3]):
            rec_id = _mb_recording_by_title(r_title, t["duration"])
            if rec_id:
                break
        if rec_id:
            rec = mb(f"/recording/{rec_id}", inc="releases+release-groups+artist-credits")
            rel_id = pick_release_for_recording(rec) if rec else None
            rel = fetch_release(rel_id) if rel_id else None
            if rel:
                rt = next((x for x in release_tracks(rel) if x["rec"] == rec_id), None)
    if not rel or not rt:
        with db.session() as conn:
            conn.execute("UPDATE tracks SET mb_status='not_found' WHERE id=?", (track_id,))
        return "not_found"
    with db.session() as conn:
        existing = conn.execute("SELECT id FROM albums WHERE mb_release_id=?", (rel["id"],)).fetchone()
        if existing:
            album_id = existing["id"]
        else:
            f = _release_fields(rel)
            album_id = conn.execute("INSERT INTO albums(title, sort_title, artist_id, added_at) VALUES(?,?,?,?)",
                                    (f["title"], db.sort_key_text(f["title"]), artist_from_credit(conn, rel.get("artist-credit")),
                                     int(time.time()))).lastrowid
            album_id = _write_album(conn, album_id, rel, 0.8, "matched")
        _write_track(conn, track_id, album_id, rt, rel)
        _repoint_keys(conn, {t["tag_artist"]}, album_id)
        _cleanup(conn)
    fetch_cover(album_id, rel)
    process_gaps(album_id)
    return "matched"


# ------------------------------------------------------------------ artist photo + bio
def _wikidata_id(relations) -> str | None:
    for rel in relations or []:
        if rel.get("type") == "wikidata":
            m = re.search(r"(Q\d+)", (rel.get("url") or {}).get("resource", ""))
            if m:
                return m.group(1)
    return None


def _save_artist_image(artist_id: int, url: str, params=None) -> str | None:
    img = http_get(url, params, raw=True)
    if not img:
        return None
    path = os.path.join(config.COVER_DIR, f"artist_{artist_id}.jpg")
    with open(path, "wb") as fh:
        fh.write(img)
    return path


def process_artist(artist_id: int) -> str:
    """Band facts from MusicBrainz, photo + bio from Wikipedia; photo fallbacks from Deezer / YouTube Music."""
    with db.session() as conn:
        a = conn.execute("SELECT id, name, mbid, image_path FROM artists WHERE id=?", (artist_id,)).fetchone()
        titles = [r[0] for r in conn.execute(
            "SELECT DISTINCT al.title FROM albums al WHERE al.artist_id=? UNION "
            "SELECT DISTINCT al.title FROM tracks t JOIN albums al ON al.id=t.album_id WHERE t.artist_id=? LIMIT 20",
            (artist_id, artist_id))]
    if not a or _is_unknown(a["name"]) or a["mbid"] == VARIOUS_MBID:
        with db.session() as conn:
            conn.execute("UPDATE artists SET info_status='skipped', info_checked=? WHERE id=?", (int(time.time()), artist_id))
        return "skipped"
    status["current"] = a["name"]
    info = dict.fromkeys(("sort_name", "artist_type", "area", "begin_year", "end_year", "genres"))
    bio = bio_url = image_path = None

    if a["mbid"] and "musicbrainz" in sources.enabled():
        data = mb(f"/artist/{a['mbid']}", inc="url-rels+genres") or {}
        life = data.get("life-span") or {}
        genres = sorted(data.get("genres") or [], key=lambda g: -(g.get("count") or 0))
        info.update({
            "sort_name": data.get("sort-name"),
            "artist_type": data.get("type"),
            "area": (data.get("area") or {}).get("name"),
            "begin_year": year_of(life.get("begin")),
            "end_year": year_of(life.get("end")) if life.get("ended") else None,
            "genres": ", ".join(" ".join(w.capitalize() for w in g["name"].split()) for g in genres[:3]) or None,
        })
        qid = _wikidata_id(data.get("relations"))
        if qid and config.ARTIST_INFO:
            try:
                ent = (http_get(f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json") or {}).get("entities", {})
                ent = next(iter(ent.values()), {})
                claims = ent.get("claims", {}).get("P18") or []
                image = claims[0]["mainsnak"]["datavalue"]["value"] if claims else None
                wiki_title = (ent.get("sitelinks", {}).get(f"{config.WIKI_LANG}wiki") or {}).get("title")
                if wiki_title:
                    summ = http_get(f"https://{config.WIKI_LANG}.wikipedia.org/api/rest_v1/page/summary/{quote(wiki_title, safe='')}") or {}
                    bio = (summ.get("extract") or "").strip() or None
                    bio_url = (summ.get("content_urls") or {}).get("desktop", {}).get("page")
                if image:
                    image_path = _save_artist_image(artist_id, f"https://commons.wikimedia.org/wiki/Special:FilePath/{quote(image)}",
                                                    {"width": 600})
            except (Offline, Throttled):
                raise
            except Exception as exc:
                log.info("Artist info lookup partly failed for %s: %s", a["name"], exc)

    has_image = image_path or (a["image_path"] and os.path.exists(a["image_path"]))
    if not has_image and config.ARTIST_INFO:
        for src in ("deezer", "youtube"):
            if src not in sources.enabled():
                continue
            try:
                found = sources.ARTISTS[src](a["name"], titles)
                if found and found.get("image"):
                    image_path = _save_artist_image(artist_id, found["image"])
                    if not bio and found.get("bio"):
                        bio = found["bio"][:1200]
                    if image_path:
                        break
            except (Offline, Throttled):
                raise
            except Exception as exc:
                log.info("%s artist lookup failed for %s: %s", src, a["name"], exc)

    with db.session() as conn:
        conn.execute("UPDATE artists SET sort_name=COALESCE(?, sort_name), artist_type=COALESCE(?, artist_type),"
                     " area=COALESCE(?, area), begin_year=COALESCE(?, begin_year), end_year=COALESCE(?, end_year),"
                     " genres=COALESCE(?, genres), bio=COALESCE(?, bio), bio_url=COALESCE(?, bio_url),"
                     " image_path=COALESCE(?, image_path), info_status='done', info_checked=? WHERE id=?",
                     (info["sort_name"], info["artist_type"], info["area"], info["begin_year"], info["end_year"],
                      info["genres"], bio, bio_url, image_path, int(time.time()), artist_id))
    return "done"


# ------------------------------------------------------------------ worker
def _next(conn, kind):
    if kind == "album":
        r = conn.execute("SELECT id FROM albums WHERE mb_status IS NULL ORDER BY added_at DESC, id DESC LIMIT 1").fetchone()
    elif kind == "track":
        r = conn.execute("SELECT t.id FROM tracks t JOIN albums al ON al.id=t.album_id WHERE t.mb_recording_id IS NULL "
                         "AND t.mb_status IS NULL AND al.mb_status='not_found' ORDER BY t.added_at DESC LIMIT 1").fetchone()
    elif kind == "gaps":
        r = conn.execute("SELECT id FROM albums WHERE mb_status IN ('matched','manual') AND gaps_checked IS NULL "
                         "AND (cover_path IS NULL OR genre IS NULL) LIMIT 1").fetchone()
    else:
        r = conn.execute("SELECT id FROM artists WHERE info_status IS NULL AND name NOT IN ('Unknown Artist','Various Artists') "
                         "AND (id IN (SELECT artist_id FROM albums) OR id IN (SELECT artist_id FROM tracks)) LIMIT 1").fetchone()
    return r["id"] if r else None


def process_gaps(album_id: int) -> str:
    try:
        fill_gaps(album_id)
    finally:
        with db.session() as conn:
            conn.execute("UPDATE albums SET gaps_checked=? WHERE id=?", (int(time.time()), album_id))
    return "done"


MAX_DEFERRALS = 3


def _defer(kind: str, item_id) -> bool:
    """Put an item off because a source was busy, at most MAX_DEFERRALS times (so an item doesn't keep
    coming back, and keep causing requests, while a source is unavailable for days)."""
    key = f"{kind}:{item_id}"
    with db.session() as conn:
        try:
            counts = json.loads(db.get_meta(conn, "lookup_deferred", "{}") or "{}")
        except ValueError:
            counts = {}
        n = counts.get(key, 0)
        if n >= MAX_DEFERRALS:
            counts.pop(key, None)
            db.set_meta(conn, "lookup_deferred", json.dumps(counts))
            return False
        counts[key] = n + 1
        if len(counts) > 20000:
            counts = dict(list(counts.items())[-10000:])
        db.set_meta(conn, "lookup_deferred", json.dumps(counts))
    return True


def _mark_error(kind, item_id, exc):
    status["last_error"] = f"{type(exc).__name__}: {exc}"
    log.warning("Lookup failed for %s %s: %s", kind, item_id, exc)
    with db.session() as conn:
        if kind == "album":
            conn.execute("UPDATE albums SET mb_status='error', mb_checked=? WHERE id=?", (int(time.time()), item_id))
        elif kind == "track":
            conn.execute("UPDATE tracks SET mb_status='error' WHERE id=?", (item_id,))
        elif kind == "gaps":
            conn.execute("UPDATE albums SET gaps_checked=? WHERE id=?", (int(time.time()), item_id))
        else:
            conn.execute("UPDATE artists SET info_status='error', info_checked=? WHERE id=?", (int(time.time()), item_id))


def run_once(retry_failed=False):
    if not _run_lock.acquire(blocking=False):
        return
    status.update(running=True, processed=0, matched=0, not_found=0, started=int(time.time()), finished=None,
                  last_error=None)
    try:
        with db.session() as conn:
            cutoff = 0 if retry_failed else int(time.time()) - RETRY_AFTER_DAYS * 86400
            conn.execute("UPDATE albums SET mb_status=NULL WHERE mb_status IN ('not_found','error') AND COALESCE(mb_checked,0)<=?",
                         (cutoff,))
            if db.get_meta(conn, "matcher_version") != MATCHER_VERSION:
                conn.execute("UPDATE albums SET mb_status=NULL WHERE mb_status='not_found'")
                conn.execute("UPDATE tracks SET mb_status=NULL WHERE mb_status IN ('not_found','unmatched')")
                db.set_meta(conn, "matcher_version", MATCHER_VERSION)
            # New sources switched on: give everything they could help with another look.
            signature = ",".join(sources.enabled())
            if db.get_meta(conn, "lookup_sources") != signature:
                conn.execute("UPDATE albums SET mb_status=NULL WHERE mb_status='not_found'")
                conn.execute("UPDATE albums SET gaps_checked=NULL")
                conn.execute("UPDATE tracks SET mb_status=NULL WHERE mb_status='not_found'")
                conn.execute("UPDATE artists SET info_status=NULL WHERE image_path IS NULL AND info_status IN ('done','skipped')")
                db.set_meta(conn, "lookup_sources", signature)
            # Errors are usually temporary (network hiccups), so they're retried on every run.
            conn.execute("UPDATE albums SET mb_status=NULL WHERE mb_status='error'")
            conn.execute("UPDATE tracks SET mb_status=NULL WHERE mb_status='error'")
            conn.execute("UPDATE artists SET info_status=NULL WHERE info_status='error'")
            if retry_failed:
                conn.execute("UPDATE tracks SET mb_status=NULL WHERE mb_status='not_found'")
        for kind, fn, phase in (("album", process_album, "Matching albums"), ("track", process_track, "Identifying loose songs"),
                                ("gaps", process_gaps, "Finding missing artwork & genres"),
                                ("artist", process_artist, "Fetching artist photos & bios")):
            if kind == "artist" and not config.ARTIST_INFO:
                continue
            status["phase"] = phase
            while True:
                if scanner.status["running"]:
                    time.sleep(5)
                    continue
                with db.session() as conn:
                    item = _next(conn, kind)
                if item is None:
                    break
                _skips.count = 0
                try:
                    result = fn(item)
                    if result == "not_found" and kind in ("album", "track") and _skips.count and _defer(kind, item):
                        # a source was skipped because it was busy: look again on a later run, not "not found"
                        raise SourceBusy("some online sources were busy; it will be looked up again later")
                except Offline as exc:
                    status["last_error"] = f"Can't reach the internet ({exc}). Will try again later."
                    return
                except Throttled as exc:
                    status["last_error"] = f"Paused: {exc}. Lookups continue automatically in 10 minutes."
                    threading.Timer(600, kick).start()
                    return
                except Exception as exc:
                    _mark_error(kind, item, exc)
                    continue
                status["processed"] += 1
                if result == "matched":
                    status["matched"] += 1
                elif result == "not_found":
                    status["not_found"] += 1
    finally:
        status.update(running=False, phase="", current="", finished=int(time.time()))
        try:
            from . import artists
            artists.run()  # names from online sources can spell an artist differently
        except Exception:
            log.exception("Merging artist spellings failed")
        _run_lock.release()


def kick(retry_failed=False):
    if retry_failed:
        threading.Thread(target=run_once, kwargs={"retry_failed": True}, daemon=True).start()
    else:
        _wake.set()


def worker():
    """Background thread: runs after every scan and once a day."""
    while True:
        _wake.wait(timeout=86400)
        _wake.clear()
        if config.METADATA_LOOKUP:
            try:
                run_once()
            except Exception:
                log.exception("Lookup run failed")


def start():
    scanner.after_scan.append(kick)
    threading.Thread(target=worker, daemon=True, name="metadata").start()


# ------------------------------------------------------------------ manual fixes (admin)
_LINKS = [
    (re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"), ""),
    (re.compile(r"deezer\.com/(?:[a-z]{2}/)?album/(\d+)"), "deezer:"),
    (re.compile(r"(?:music|itunes)\.apple\.com/.*?/(?:album/[^/?]+/)?(\d{6,})"), "itunes:"),
    (re.compile(r"music\.youtube\.com/browse/(MPREb_[\w-]+)"), "ytm:"),
]


def _summarize(r: dict, source: str) -> dict:
    rg = r.get("release-group") or {}
    cover = r.get("_cover_url") or (f"https://coverartarchive.org/release/{r['id']}/front-250" if source == "musicbrainz" else None)
    return {"id": r["id"], "source": sources.SOURCE_NAMES[source], "title": r.get("title"),
            "artist": credit_name(r.get("artist-credit")), "date": r.get("date"), "country": r.get("country"),
            "track_count": r.get("track-count") or sum(m.get("track-count", 0) or len(m.get("tracks") or []) for m in r.get("media", [])),
            "format": ", ".join(sorted({m.get("format") for m in r.get("media", []) if m.get("format")})),
            "type": rg.get("primary-type"), "status": r.get("status") if source == "musicbrainz" else None,
            "score": r.get("score"), "cover": cover}


def candidates(album_id: int, query: str | None = None, artist: str | None = None) -> list:
    """Search results from every enabled source for the "Fix album info" dialog (or the release a pasted link points to)."""
    with db.session() as conn:
        al, tracks = _album_rows(conn, album_id)
    if not al:
        return []
    q = (query or "").strip()
    for pattern, prefix in _LINKS:
        m = pattern.search(q)
        if m:
            rid = prefix + m.group(m.lastindex or 0)
            rel = fetch_release(rid)
            return [_summarize(rel, sources.source_of(rid))] if rel else []
    title = q or _most_common(t["tag_album"] for t in tracks) or al["title"]
    if artist is None:
        artist = _most_common(t["tag_albumartist"] or t["tag_artist"] for t in tracks) or al["artist_name"]
    artist = None if not artist or _is_unknown(artist) else artist
    out = []
    for src in sources.enabled():
        try:
            found = search_releases(title, artist, limit=12) if src == "musicbrainz" else sources.SEARCH_ALBUMS[src](title, artist)
        except (Offline, Throttled):
            if src == "musicbrainz":
                raise
            continue
        except Exception as exc:
            log.info("%s search failed: %s", src, exc)
            continue
        out += [_summarize(r, src) for r in found[:8]]
    return out


def apply_manual(album_id: int, release_id: str) -> int:
    rel = fetch_release(release_id)
    if not rel:
        raise ValueError("MusicBrainz has no release with that ID")
    with db.session() as conn:
        _, tracks = _album_rows(conn, album_id)
        conn.execute("UPDATE tracks SET mb_recording_id=NULL WHERE album_id=?", (album_id,))
    new_id = apply_release(album_id, rel, tracks, 1.0, state="manual", force_cover=True)
    kick()  # fetch info for any new artists
    return new_id


def reset_album(album_id: int):
    """Forget the online match and go back to the file tags; won't be looked up again automatically."""
    with db.session() as conn:
        al, tracks = _album_rows(conn, album_id)
        if not al:
            return
        title = _most_common(t["tag_album"] for t in tracks) or al["title"]
        album_artist = _most_common(t["tag_albumartist"] or t["tag_artist"] for t in tracks) or al["artist_name"]
        artist_id = scanner._artist_id(conn, album_artist, {})
        if al["cover_source"] == "online" and al["cover_path"] and os.path.exists(al["cover_path"]):
            if al["cover_path"].startswith(config.COVER_DIR + os.sep):  # never a file in the music folder
                os.remove(al["cover_path"])
            conn.execute("UPDATE albums SET cover_path=NULL, cover_source=NULL WHERE id=?", (album_id,))
        conn.execute("UPDATE albums SET title=?, sort_title=?, artist_id=?, release_date=NULL, release_type=NULL,"
                     " secondary_types=NULL, label=NULL, mb_release_id=NULL, mb_release_group_id=NULL, mb_status='ignored',"
                     " mb_score=NULL, mb_checked=? WHERE id=?",
                     (title, db.sort_key_text(title), artist_id, int(time.time()), album_id))
        # Make the next scan re-read these files and restore their tag values.
        conn.execute("UPDATE tracks SET mb_recording_id=NULL, artist_credit=NULL, mb_status='ignored', mtime=0 "
                     "WHERE album_id=?", (album_id,))
    threading.Thread(target=scanner.scan, daemon=True).start()


def summary(conn) -> dict:
    def counts(sql):
        return {r[0] or "pending": r[1] for r in conn.execute(sql)}
    return {
        "pace": ratelimit.snapshot(), "pace_setting": config.LOOKUP_PACE,
        "enabled": config.METADATA_LOOKUP,
        "acoustid": bool(config.ACOUSTID_API_KEY and FPCALC),
        "acoustid_key_set": bool(config.ACOUSTID_API_KEY),
        "fpcalc": bool(FPCALC),
        "albums": counts("SELECT mb_status, COUNT(*) FROM albums GROUP BY mb_status"),
        "sources": [sources.SOURCE_NAMES[s] for s in sources.enabled()],
        "matched_by": counts("SELECT CASE WHEN mb_release_id LIKE 'deezer:%' THEN 'Deezer' WHEN mb_release_id LIKE 'itunes:%' "
                             "THEN 'Apple Music' WHEN mb_release_id LIKE 'ytm:%' THEN 'YouTube Music' ELSE 'MusicBrainz' END, "
                             "COUNT(*) FROM albums WHERE mb_status IN ('matched','manual') GROUP BY 1"),
        "loose_tracks": counts("SELECT t.mb_status, COUNT(*) FROM tracks t JOIN albums al ON al.id=t.album_id "
                               "WHERE al.mb_status='not_found' AND t.mb_recording_id IS NULL GROUP BY t.mb_status"),
        "artists_with_photos": conn.execute("SELECT COUNT(*) FROM artists WHERE image_path IS NOT NULL").fetchone()[0],
        "status": status,
    }
