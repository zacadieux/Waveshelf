"""Requests: find a song or an album on YouTube Music and download it into the library.

Anyone can search and request. An admin's request starts at once; other users' requests wait for an
admin to approve them (unless REQUESTS_NEED_APPROVAL is off). One request downloads at a time, each
song paced like podcast downloads, so YouTube isn't hammered. Files are tagged (title, artist,
album, track number, year) with the album cover saved next to them, under
the music folder as <Artist>/<Album>/NN Title (joining folders that are already there), and a library
scan picks them up when the request is done. If the music folder is read-only, they go to the data
folder instead and are moved into the library once it becomes writable.
"""
import logging
import os
import re
import shutil
import subprocess
import threading
import time

import httpx

from . import config, db, ratelimit

log = logging.getLogger("waveshelf.requests")

SCHEMA = """
CREATE TABLE IF NOT EXISTS music_requests (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,              -- 'song' or 'album'
    source_id TEXT NOT NULL,         -- YouTube Music videoId (song) or browseId (album)
    title TEXT, artist TEXT, album TEXT, year TEXT, cover_url TEXT,
    status TEXT NOT NULL,            -- waiting, queued, downloading, done, failed, denied
    total INTEGER DEFAULT 0, done INTEGER DEFAULT 0,
    error TEXT, created INTEGER NOT NULL, finished INTEGER
);
CREATE INDEX IF NOT EXISTS idx_requests_status ON music_requests(status, created);
-- Suggestions: albums and singles by artists in the library that the library doesn't have.
CREATE TABLE IF NOT EXISTS request_artists (
    artist_id INTEGER PRIMARY KEY, yt_id TEXT, checked INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS request_suggestions (
    browse_id TEXT PRIMARY KEY, artist_id INTEGER NOT NULL, title TEXT, artist TEXT, year TEXT,
    type TEXT, cover_url TEXT, found INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS request_hidden (browse_id TEXT PRIMARY KEY);  -- old, shared by everyone
CREATE TABLE IF NOT EXISTS request_hides (
    user_id INTEGER NOT NULL, browse_id TEXT NOT NULL, PRIMARY KEY (user_id, browse_id)
);
"""
ACTIVE = ("waiting", "queued", "downloading")
MAX_ACTIVE_PER_USER = 25
_wake = threading.Event()
_started = False
_lock = threading.Lock()


def init(conn) -> None:
    conn.executescript(SCHEMA)
    # Hidden suggestions used to be shared; give the old ones to the admins (who were the only ones using them).
    if conn.execute("SELECT 1 FROM request_hidden LIMIT 1").fetchone():
        conn.execute("INSERT OR IGNORE INTO request_hides(user_id, browse_id) "
                     "SELECT u.id, h.browse_id FROM users u, request_hidden h WHERE u.is_admin=1")
        conn.execute("DELETE FROM request_hidden")
    # A restart in the middle of a download: try it again.
    conn.execute("UPDATE music_requests SET status='queued' WHERE status='downloading'")


# ------------------------------------------------------------------ searching
def _thumb(thumbs, size=544):
    from .sources import _yt_thumb
    url = _yt_thumb(thumbs)
    return re.sub(r"=w\d+-h\d+", f"=w{size}-h{size}", url) if url else None


def _in_library(conn, kind, title, artist) -> bool:
    t, a = db.fold(title or ""), db.fold(artist or "")
    if not t:
        return False
    if kind == "album":
        sql = ("SELECT 1 FROM albums al JOIN artists ar ON ar.id=al.artist_id "
               "WHERE ws_fold(al.title)=? AND (?='' OR ws_fold(ar.name)=?) LIMIT 1")
    else:
        sql = ("SELECT 1 FROM tracks tr JOIN artists ar ON ar.id=tr.artist_id "
               "WHERE ws_fold(tr.title)=? AND (?='' OR ws_fold(COALESCE(tr.artist_credit, ar.name)) LIKE ? || '%') LIMIT 1")
    return conn.execute(sql, (t, a, a)).fetchone() is not None


def search(q: str, kind: str = "album") -> list[dict]:
    from .sources import _yt, _yt_call, _yt_seconds
    q = (q or "").strip()
    if len(q) < 2:
        return []
    kind = "song" if kind == "song" else "album"
    res = _yt_call(_yt().search, q, filter="songs" if kind == "song" else "albums", limit=20)
    if res is None:
        raise RuntimeError("YouTube Music didn't answer. Try again in a minute.")
    out = []
    with db.session() as conn:
        for r in res:
            artists = ", ".join(a.get("name") for a in r.get("artists") or [] if a.get("name"))
            if kind == "song" and r.get("videoId"):
                album = r.get("album") or {}
                out.append({"kind": "song", "source_id": r["videoId"], "title": r.get("title"), "artist": artists,
                            "album": album.get("name"), "album_id": album.get("id"),
                            "duration": r.get("duration_seconds") or _yt_seconds(r), "cover_url": _thumb(r.get("thumbnails")),
                            "in_library": _in_library(conn, "song", r.get("title"), artists)})
            elif kind == "album" and r.get("browseId"):
                out.append({"kind": "album", "source_id": r["browseId"], "title": r.get("title"), "artist": artists,
                            "year": str(r.get("year") or "") or None, "type": r.get("type") or "Album",
                            "cover_url": _thumb(r.get("thumbnails")),
                            "in_library": _in_library(conn, "album", r.get("title"), artists)})
    return out


# ------------------------------------------------------------------ suggestions from artists you have
SUGGEST_ARTISTS = 30          # the most-listened (then biggest) artists in the library
SUGGEST_REFRESH = 7 * 86400   # look each artist up again after a week
_suggest_lock = threading.Lock()
_suggesting = {"running": False, "done": 0, "total": 0}


def _strip_edition(title: str) -> str:
    """'Album (Deluxe Edition)' and 'Album [2011 Remaster]' are the same album as 'Album'."""
    return db.fold(re.sub(r"\s*[\(\[][^\)\]]*(deluxe|edition|remaster|expanded|anniversary|bonus|version)[^\)\]]*[\)\]]", "", title or "", flags=re.I))


def _top_artists(conn, uid: int) -> list:
    """One person's main artists: what they played lately and liked, then the ones they have the most of."""
    return conn.execute(
        "SELECT a.id, a.name FROM artists a JOIN albums al ON al.artist_id=a.id "
        "LEFT JOIN tracks t ON t.album_id=al.id "
        "LEFT JOIN plays p ON p.track_id=t.id AND p.user_id=? AND p.played_at > ? "
        "LEFT JOIN likes l ON l.track_id=t.id AND l.user_id=? "
        "WHERE LOWER(a.name) NOT IN ('various artists', 'unknown artist', 'soundtrack') "
        "GROUP BY a.id ORDER BY COUNT(p.id) + 3 * COUNT(DISTINCT l.track_id) DESC, COUNT(DISTINCT t.id) DESC LIMIT ?",
        (uid, int(time.time()) - 90 * 86400, uid, SUGGEST_ARTISTS)).fetchall()


def _everyones_artists(conn) -> list:
    """Every account's main artists (looked up once, shared): each person's favourites take turns."""
    lists = [_top_artists(conn, r[0]) for r in conn.execute("SELECT id FROM users ORDER BY id")]
    out, seen = [], set()
    for i in range(SUGGEST_ARTISTS):
        for lst in lists:
            if i < len(lst) and lst[i]["id"] not in seen:
                seen.add(lst[i]["id"])
                out.append(lst[i])
    return out


def _find_yt_artist(name: str, owned: list[str]) -> tuple[str | None, dict]:
    from .metadata import sim
    from .sources import _yt, _yt_call
    for r in _yt_call(_yt().search, name, filter="artists", limit=5) or []:
        if not r.get("browseId") or sim(r.get("artist") or r.get("title"), name) < 0.9:
            continue
        info = _yt_call(_yt().get_artist, r["browseId"]) or {}
        releases = ((info.get("albums") or {}).get("results") or []) + ((info.get("singles") or {}).get("results") or [])
        # Same name, different artist? Trust it when it has one of the albums we own (or we can't tell).
        if owned and releases and not any(sim(x.get("title"), t) > 0.85 for x in releases for t in owned):
            continue
        return r["browseId"], info
    return None, {}


def refresh_suggestions(force: bool = False) -> None:
    """Look up the library's main artists on YouTube Music (paced, at most weekly per artist)."""
    if not _suggest_lock.acquire(blocking=False):
        return
    try:
        with db.session() as conn:
            artists = _everyones_artists(conn)
            seen = {r["artist_id"]: r for r in conn.execute("SELECT * FROM request_artists")}
        due = [a for a in artists if force or a["id"] not in seen or seen[a["id"]]["checked"] < time.time() - SUGGEST_REFRESH]
        _suggesting.update(running=True, done=0, total=len(due))
        from .sources import _yt, _yt_call
        for a in due:
            with db.session() as conn:
                owned = [r[0] for r in conn.execute("SELECT title FROM albums WHERE artist_id=?", (a["id"],))]
            known = seen.get(a["id"])
            from .metadata import Offline, SourceBusy
            try:
                if known and known["yt_id"]:
                    yt_id, info = known["yt_id"], _yt_call(_yt().get_artist, known["yt_id"]) or {}
                else:
                    yt_id, info = _find_yt_artist(a["name"], owned)
            except (ratelimit.Busy, SourceBusy, Offline):
                break  # resting or offline: carry on another time, without marking anyone as looked up
            except Exception as exc:
                log.info("Suggestions for %s skipped: %s", a["name"], exc)
                yt_id, info = None, {}
            mine = {_strip_edition(t) for t in owned}
            found = []
            for kind, key in (("Album", "albums"), ("Single", "singles")):
                for x in ((info.get(key) or {}).get("results") or [])[:12]:
                    if x.get("browseId") and _strip_edition(x.get("title")) not in mine:
                        kind_here = "EP" if "ep" in str(x.get("type") or "").lower() else kind
                        found.append((x["browseId"], a["id"], x.get("title"), a["name"], str(x.get("year") or "") or None,
                                      kind_here, _thumb(x.get("thumbnails")), int(time.time())))
            with db.session() as conn:
                conn.execute("INSERT OR REPLACE INTO request_artists(artist_id, yt_id, checked) VALUES(?,?,?)",
                             (a["id"], yt_id, int(time.time())))
                conn.execute("DELETE FROM request_suggestions WHERE artist_id=?", (a["id"],))
                conn.executemany("INSERT OR REPLACE INTO request_suggestions VALUES(?,?,?,?,?,?,?,?)", found)
            _suggesting["done"] += 1
    finally:
        _suggesting["running"] = False
        _suggest_lock.release()


def suggestions(user: dict) -> dict:
    """Suggestions grouped by artist, most-listened artists first. Starts a refresh in the background
    when artists are due for a look (the page shows what's known meanwhile)."""
    with db.session() as conn:
        order = {r["id"]: i for i, r in enumerate(_top_artists(conn, user["id"]))}
        checked = {r["artist_id"]: r["checked"] for r in conn.execute("SELECT artist_id, checked FROM request_artists")}
        rows = conn.execute(
            "SELECT s.* FROM request_suggestions s WHERE s.browse_id NOT IN (SELECT browse_id FROM request_hides WHERE user_id=?) "
            "AND s.browse_id NOT IN (SELECT source_id FROM music_requests WHERE status<>'denied' AND status<>'failed') "
            "ORDER BY CASE type WHEN 'Album' THEN 0 WHEN 'EP' THEN 1 ELSE 2 END, year DESC", (user["id"],)).fetchall()
        # Albums that arrived in the library since the last look (another request, a copy) drop out.
        owned = {}
        for r in conn.execute("SELECT artist_id, title FROM albums"):
            owned.setdefault(r[0], set()).add(_strip_edition(r[1]))
    groups: dict[int, dict] = {}
    for r in rows:
        if r["artist_id"] not in order or _strip_edition(r["title"]) in owned.get(r["artist_id"], set()):
            continue
        g = groups.setdefault(r["artist_id"], {"artist_id": r["artist_id"], "artist": r["artist"], "items": []})
        if len(g["items"]) < 10:
            g["items"].append({"kind": "album", "source_id": r["browse_id"], "title": r["title"], "artist": r["artist"],
                               "year": r["year"], "type": r["type"], "cover_url": r["cover_url"], "in_library": False})
    stale = any(a not in checked or checked[a] < time.time() - SUGGEST_REFRESH for a in order)
    if stale and config.REQUESTS and not _suggesting["running"]:
        threading.Thread(target=refresh_suggestions, daemon=True, name="request-suggestions").start()
    return {"groups": sorted(groups.values(), key=lambda g: order.get(g["artist_id"], 999)),
            "looking": _suggesting["running"] or stale, "progress": dict(_suggesting)}


def hide_suggestion(user: dict, browse_id: str) -> None:
    with db.session() as conn:
        conn.execute("INSERT OR IGNORE INTO request_hides(user_id, browse_id) VALUES(?,?)", (user["id"], browse_id))


# ------------------------------------------------------------------ the queue
def needs_approval(user: dict) -> bool:
    """Admins, and people an admin lets request without approval, skip the wait."""
    return config.REQUESTS_NEED_APPROVAL and not user.get("is_admin") and not user.get("request_auto")


def create(user: dict, item: dict) -> dict:
    kind = "song" if item.get("kind") == "song" else "album"
    sid = str(item.get("source_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", sid):
        raise ValueError("That result can't be requested.")
    status = "waiting" if needs_approval(user) else "queued"
    with db.session() as conn:
        same = conn.execute(f"SELECT id, status FROM music_requests WHERE source_id=? AND status IN ({','.join('?' * len(ACTIVE))}, 'done')",
                            (sid, *ACTIVE)).fetchone()
        if same:
            raise ValueError("Already requested." if same["status"] != "done" else "Already downloaded: it's in your library.")
        mine = conn.execute(f"SELECT COUNT(*) FROM music_requests WHERE user_id=? AND status IN ({','.join('?' * len(ACTIVE))})",
                            (user["id"], *ACTIVE)).fetchone()[0]
        if mine >= MAX_ACTIVE_PER_USER:
            raise ValueError(f"You have {mine} requests waiting. Wait for some to finish first.")
        clip = lambda v, n=300: (str(v)[:n] if v else None)  # noqa: E731
        rid = conn.execute(
            "INSERT INTO music_requests(user_id,kind,source_id,title,artist,album,year,cover_url,status,created) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (user["id"], kind, sid, clip(item.get("title")), clip(item.get("artist")), clip(item.get("album")),
             clip(item.get("year"), 10), clip(item.get("cover_url"), 1000), status, int(time.time()))).lastrowid
    if status == "queued":
        start()
    return get(rid)


def get(rid: int) -> dict | None:
    with db.session() as conn:
        r = conn.execute("SELECT r.*, u.username FROM music_requests r LEFT JOIN users u ON u.id=r.user_id WHERE r.id=?",
                         (rid,)).fetchone()
    return dict(r) if r else None


def listing(user: dict) -> list[dict]:
    with db.session() as conn:
        where, args = ("", ()) if user["is_admin"] else ("WHERE r.user_id=?", (user["id"],))
        return [dict(r) for r in conn.execute(
            f"SELECT r.*, u.username FROM music_requests r LEFT JOIN users u ON u.id=r.user_id {where} "
            "ORDER BY CASE WHEN r.status IN ('waiting','queued','downloading') THEN 0 ELSE 1 END, r.created DESC LIMIT 200", args)]


def set_status(rid: int, status: str) -> None:
    with db.session() as conn:
        conn.execute("UPDATE music_requests SET status=?, error=NULL, finished=NULL, done=0 WHERE id=?", (status, rid))
    if status == "queued":
        start()


def remove(rid: int) -> None:
    with db.session() as conn:
        conn.execute("DELETE FROM music_requests WHERE id=? AND status<>'downloading'", (rid,))


# ------------------------------------------------------------------ where files go
def _writable(folder: str) -> bool:
    """True if new files can be made here (a :ro mount or a read-only drive says no)."""
    try:
        if not os.path.isdir(folder) or not os.access(folder, os.W_OK):
            return False
        probe = os.path.join(folder, f".waveshelf-write-test-{os.getpid()}")
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


def target_dir() -> str:
    """Where requested music goes: REQUESTS_DIR if set, else the main music folder if Waveshelf may
    write to it, else the data folder (scanned too)."""
    if config.REQUESTS_DIR:
        return config.REQUESTS_DIR
    main = next((os.path.abspath(d) for d in config.MUSIC_DIRS if os.path.abspath(d) != os.path.abspath(config.REQUESTS_FALLBACK_DIR)), None)
    if main and _writable(main):
        return main
    return config.REQUESTS_FALLBACK_DIR


def where() -> dict:
    t = target_dir()
    return {"folder": t, "in_library": t != config.REQUESTS_FALLBACK_DIR}


def _folder_key(name: str) -> str:
    """'Night Shift (2005)', 'night shift' and 'Night Shift [Deluxe]' look for the same folder only when
    the brackets hold a year; anything else in brackets is part of the name."""
    return db.fold(re.sub(r"\s*[\(\[]\s*(19|20)\d\d\s*[\)\]]\s*$", "", name or ""))


def _child(parent: str, name: str, fallback: str) -> str:
    """The existing sub-folder that's the same name (any capitals, accents or a year in brackets), or a new one."""
    want = _folder_key(name)
    try:
        for entry in os.scandir(parent):
            if entry.is_dir() and want and _folder_key(entry.name) == want:
                return entry.path
    except OSError:
        pass
    return os.path.join(parent, safe_name(name, fallback))


def _library_artist(name: str) -> str:
    """The artist's name as the library already spells it ("Joyner Lucas", not "JOYNER LUCAS")."""
    with db.session() as conn:
        r = conn.execute("SELECT name FROM artists WHERE ws_fold(name)=? ORDER BY (mbid IS NULL), id LIMIT 1", (db.fold(name),)).fetchone()
    return r["name"] if r else name


def album_folder(artist: str, album: str) -> str:
    root = target_dir()
    artist_dir = _child(root, artist, "Unknown Artist")
    folder = _child(artist_dir, album, "Singles")
    os.makedirs(folder, exist_ok=True)
    return folder


def move_earlier_downloads() -> int:
    """Requests saved in the data folder before the music folder was writable: file them in the
    library (same Artist/Album matching; nothing in the library is replaced). Returns files moved."""
    src_root, dest_root = config.REQUESTS_FALLBACK_DIR, target_dir()
    if dest_root == src_root or not os.path.isdir(src_root):
        return 0
    moved = 0
    for artist in sorted(os.listdir(src_root)):
        a_path = os.path.join(src_root, artist)
        if not os.path.isdir(a_path):
            continue
        for album in sorted(os.listdir(a_path)):
            al_path = os.path.join(a_path, album)
            if not os.path.isdir(al_path):
                continue
            dest = album_folder(_library_artist(artist), album)
            for f in sorted(os.listdir(al_path)):
                target = os.path.join(dest, f)
                if os.path.exists(target):
                    continue
                try:
                    shutil.move(os.path.join(al_path, f), target)
                    moved += 1
                except OSError as exc:
                    log.warning("Couldn't move %s into the library: %s", f, exc)
    for dirpath, _dirs, _files in sorted(os.walk(src_root), key=lambda x: -len(x[0])):  # tidy empty folders
        if dirpath != src_root:
            try:
                os.rmdir(dirpath)
            except OSError:
                pass
    if moved:
        log.info("Moved %s requested file(s) from the data folder into the music library", moved)
    return moved


# ------------------------------------------------------------------ downloading
_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def safe_name(s: str, fallback: str) -> str:
    s = _BAD.sub(" ", s or "").strip().strip(".")
    s = re.sub(r"\s+", " ", s)[:120]
    return s or fallback


def _first_artist(artist: str) -> str:
    return re.split(r"\s*(?:,|&| feat\.? | ft\.? )\s*", artist or "", maxsplit=1)[0].strip() or artist


def _save_cover(url: str | None, folder: str) -> None:
    dest = os.path.join(folder, "cover.jpg")
    if not url or os.path.exists(dest):
        return
    try:
        ratelimit.acquire("download:" + (httpx.URL(url).host or "covers"), max_wait=60)
        r = httpx.get(url, timeout=30, follow_redirects=True)
        if r.status_code == 200 and r.content[:3] == b"\xff\xd8\xff":
            with open(dest, "wb") as f:
                f.write(r.content)
    except Exception as exc:
        log.info("Couldn't save the cover: %s", exc)


def _tag(path: str, title, artist, album, album_artist, track_no, year) -> str:
    """Write tags; WebM audio is moved into an .opus file first (same sound, a format that takes tags)."""
    if path.endswith(".webm") and shutil.which("ffmpeg"):
        opus = path[:-5] + ".opus"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", path, "-vn", "-c:a", "copy", opus], check=True)
        os.remove(path)
        path = opus
    import mutagen
    f = mutagen.File(path, easy=True)
    if f is None:
        return path
    if f.tags is None:
        f.add_tags()
    tags = {"title": title, "artist": artist, "album": album, "albumartist": album_artist,
            "tracknumber": str(track_no) if track_no else None, "date": year}
    for k, v in tags.items():
        if v:
            try:
                f[k] = [str(v)]
            except Exception:
                pass
    f.save()
    return path


def _download_track(video_id, folder, title, artist, album, album_artist, track_no, year) -> str:
    from .podcast_sources import youtube_download
    base = os.path.join(folder, safe_name(f"{track_no:02d} {title}" if track_no else title, video_id))
    have = _existing_song(folder, title)
    if have:
        return have  # the album folder already has this song (any format, any numbering): keep it
    ratelimit.acquire("download:www.youtube.com", max_wait=600)
    path = youtube_download(video_id, base, config.PODCAST_DOWNLOAD_KBPS)
    return _tag(path, title, artist, album, album_artist, track_no, year)


_AUDIO = (".mp3", ".m4a", ".flac", ".opus", ".ogg", ".oga", ".wav", ".aac", ".wma", ".alac", ".aiff", ".webm")


def _existing_song(folder: str, title: str) -> str | None:
    want = db.fold(title)
    try:
        for f in os.listdir(folder):
            stem, ext = os.path.splitext(f)
            if ext.lower() in _AUDIO and db.fold(re.sub(r"^\s*\d{1,3}[\s.\-_]+", "", stem)) == want:
                return os.path.join(folder, f)
    except OSError:
        pass
    return None


def _progress(rid, **kv):
    with db.session() as conn:
        sets = ", ".join(f"{k}=?" for k in kv)
        conn.execute(f"UPDATE music_requests SET {sets} WHERE id=?", (*kv.values(), rid))


def _run_song(r) -> None:
    from .sources import _yt, _yt_call
    album, year, track_no, cover = r["album"], r["year"], None, r["cover_url"]
    album_artist = _library_artist(_first_artist(r["artist"]))
    info = _yt_call(_yt().get_song, r["source_id"]) or {}
    details = info.get("videoDetails") or {}
    title = r["title"] or details.get("title") or r["source_id"]
    # With its album when YouTube Music knows it (joining that album's folder if it's already there);
    # otherwise in the artist's "Singles" folder.
    folder = album_folder(album_artist, album or "Singles")
    _progress(r["id"], total=1, done=0)
    _download_track(r["source_id"], folder, title, r["artist"], album or "Singles", album_artist, track_no, year)
    if album:
        _save_cover(cover, folder)
    _progress(r["id"], done=1)


def _run_album(r) -> None:
    from .sources import _yt, _yt_call, _yt_thumb
    a = _yt_call(_yt().get_album, r["source_id"])
    if not a:
        raise RuntimeError("YouTube Music didn't return the album. Try again later.")
    album = a.get("title") or r["title"]
    album_artist = ", ".join(x.get("name") for x in a.get("artists") or [] if x.get("name")) or r["artist"]
    album_artist = _library_artist(album_artist)
    year = str(a.get("year") or r["year"] or "") or None
    tracks = [t for t in a.get("tracks") or [] if t.get("videoId")]
    if not tracks:
        raise RuntimeError("YouTube Music has no playable songs for this album.")
    folder = album_folder(_first_artist(album_artist), album)
    _save_cover(_yt_thumb(a.get("thumbnails")) or r["cover_url"], folder)
    _progress(r["id"], total=len(tracks), done=0, title=album, artist=album_artist, year=year)
    failed = []
    for i, t in enumerate(tracks, 1):
        artist = ", ".join(x.get("name") for x in t.get("artists") or [] if x.get("name")) or album_artist
        try:
            _download_track(t["videoId"], folder, t.get("title") or f"Track {i}", artist, album, album_artist,
                            t.get("trackNumber") or i, year)
        except Exception as exc:
            from .podcast_sources import explain_youtube_error
            failed.append(f"{t.get('title') or i}: {explain_youtube_error(exc)}")
        _progress(r["id"], done=i)
    if failed and len(failed) == len(tracks):
        raise RuntimeError(failed[0])
    if failed:
        _progress(r["id"], error=f"{len(failed)} of {len(tracks)} songs couldn't be downloaded. " + failed[0])


def _next():
    with db.session() as conn:
        return conn.execute("SELECT * FROM music_requests WHERE status='queued' ORDER BY created LIMIT 1").fetchone()


def _startup():
    try:
        os.makedirs(target_dir(), exist_ok=True)
        if move_earlier_downloads():
            _scan_soon()
    except Exception:
        log.exception("Couldn't file earlier requests in the library")
    _worker()


def _worker():
    while True:
        r = _next()
        if not r:
            _wake.wait(300)
            _wake.clear()
            continue
        _progress(r["id"], status="downloading", error=None)
        try:
            (_run_album if r["kind"] == "album" else _run_song)(r)
            _progress(r["id"], status="done", finished=int(time.time()))
            _scan_soon()
        except ratelimit.Busy as exc:
            # YouTube is resting (it pushed back, or we're at our hourly limit): back in line; songs already
            # downloaded stay, and the request carries on from there once YouTube is ready again
            log.info("Request %s waits: %s", r["id"], exc)
            _progress(r["id"], status="queued", error=f"Waiting: {exc}. It carries on by itself.")
            time.sleep(max(120, min(getattr(exc, "wait", 120), 1800)))
        except Exception as exc:
            from .podcast_sources import explain_youtube_error
            msg = explain_youtube_error(exc) if "yt_dlp" in type(exc).__module__ else str(exc)
            log.warning("Request %s failed: %s", r["id"], msg)
            _progress(r["id"], status="failed", error=msg[:500], finished=int(time.time()))


def _scan_soon():
    from . import scanner
    def run():
        for _ in range(60):  # a scan already running: wait for it, then scan again
            if not scanner.status.get("running"):
                scanner.scan()
                return
            time.sleep(10)
    threading.Thread(target=run, daemon=True).start()


def start() -> None:
    global _started
    if not config.REQUESTS:
        return
    with _lock:
        if not _started:
            _started = True
            threading.Thread(target=_startup, daemon=True, name="requests").start()
    _wake.set()
