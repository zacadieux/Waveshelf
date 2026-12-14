"""Extra music-info sources used when MusicBrainz doesn't know an album, or lacks artwork,
genres or artist photos: Deezer, Apple Music (iTunes) and YouTube Music.

Every adapter returns data shaped like a MusicBrainz release, so the matching and saving code in
metadata.py works unchanged. IDs are prefixed with the source ("deezer:302127", "itunes:…", "ytm:…").
"""
import logging
import re

from . import cleanup, config

log = logging.getLogger("waveshelf.sources")

SOURCE_NAMES = {"musicbrainz": "MusicBrainz", "deezer": "Deezer", "itunes": "Apple Music", "youtube": "YouTube Music"}


def enabled() -> list[str]:
    return [s for s in config.METADATA_SOURCES if s in SOURCE_NAMES]


def source_of(release_id: str | None) -> str:
    if not release_id:
        return "musicbrainz"
    prefix = release_id.split(":", 1)[0]
    return {"deezer": "deezer", "itunes": "itunes", "ytm": "youtube"}.get(prefix, "musicbrainz")


def _http_get(url, params=None, raw=False):
    from .metadata import http_get  # shared rate limiting / retry handling
    return http_get(url, params, raw=raw)


def _credit(names: list[str], ids: list | None = None) -> list[dict]:
    names = [n for n in names if n] or ["Unknown Artist"]
    out = []
    for i, n in enumerate(names):
        join = "" if i == len(names) - 1 else (" & " if i == len(names) - 2 else ", ")
        out.append({"name": n, "joinphrase": join, "artist": {"id": None, "name": n, "sort-name": None}})
    return out


def _feat_credit(main_names: list[str], feat_text: str) -> list[dict]:
    """[main…] + ' feat. ' + featured artists, shaped like a MusicBrainz credit."""
    credit = _credit(main_names)
    credit[-1]["joinphrase"] = " feat. "
    feats = [f.strip() for f in re.split(r"\s*(?:,|&| and )\s*", feat_text) if f.strip()]
    return credit + _credit(feats)


def _release(source_id, title, artists, date, rtype, compilation, label, genre, cover, tracks, track_count=None):
    """Build a MusicBrainz-shaped release dict. tracks: [(disc, no, title, seconds, track_id, [artist names])].
    Featured artists that these services put in titles ("Song (feat. X)") are moved into the credit."""
    media = {}
    for disc, no, t, secs, tid, tartists in tracks:
        main = [a for a in (tartists or []) if a] or artists
        clean, found = cleanup.clean_title(t or "", main[0] if main else None)
        credit = _credit(main) if tartists else None
        if found and " feat. " in found:
            credit = _feat_credit(main, found.split(" feat. ", 1)[1])
        media.setdefault(disc or 1, []).append({
            "position": no, "title": clean, "length": int(secs * 1000) if secs else None,
            "recording": {"id": tid, "title": clean},
            "artist-credit": credit,
        })
    title = cleanup.clean_title(title or "", artists[0] if artists else None)[0]
    return {
        "id": source_id, "title": title, "date": date, "status": "Official", "country": None,
        "artist-credit": _credit(artists),
        "label-info": [{"label": {"name": label}}] if label else [],
        "genres": [{"name": genre, "count": 1}] if genre else [],
        "release-group": {"id": None, "primary-type": rtype or "Album",
                          "secondary-types": ["Compilation"] if compilation else [], "first-release-date": date},
        "media": [{"position": d, "tracks": sorted(ts, key=lambda x: x["position"] or 0)} for d, ts in sorted(media.items())],
        "track-count": track_count or len(tracks),
        "_cover_url": cover,
    }


def _candidate(source_id, title, artists, track_count, date, rank, rtype=None, extra=None):
    """A lightweight search result, shaped like a MusicBrainz release search hit."""
    c = {"id": source_id, "title": title, "artist-credit": _credit(artists), "track-count": track_count or 0,
         "date": date, "score": max(100 - rank * 6, 40), "status": "Official",
         "release-group": {"primary-type": rtype or "Album"}, "media": []}
    c.update(extra or {})
    return c


# ------------------------------------------------------------------ Deezer (api.deezer.com, no key needed)
DZ = "https://api.deezer.com"
_DZ_TYPES = {"album": "Album", "single": "Single", "ep": "EP", "compile": "Album"}


def _dz_q(s):
    return '"' + (s or "").replace('"', " ") + '"'


def deezer_search_albums(title, artist):
    q = f"album:{_dz_q(title)}" + (f" artist:{_dz_q(artist)}" if artist else "")
    data = _http_get(f"{DZ}/search/album", {"q": q, "limit": 10}) or {}
    return [_candidate(f"deezer:{a['id']}", a.get("title"), [(a.get("artist") or {}).get("name")],
                       a.get("nb_tracks"), None, i, _DZ_TYPES.get(a.get("record_type"), "Album"),
                       {"_cover_url": a.get("cover_xl")})
            for i, a in enumerate(data.get("data", []))]


def deezer_album(album_id):
    a = _http_get(f"{DZ}/album/{album_id}") or {}
    if not a.get("id") or a.get("error"):
        return None
    tracks = (_http_get(f"{DZ}/album/{album_id}/tracks", {"limit": 500}) or {}).get("data", [])
    genre = next((g.get("name") for g in (a.get("genres") or {}).get("data", [])), None)
    return _release(
        f"deezer:{a['id']}", a.get("title"), [(a.get("artist") or {}).get("name")], a.get("release_date"),
        _DZ_TYPES.get(a.get("record_type"), "Album"), a.get("record_type") == "compile", a.get("label"), genre,
        a.get("cover_xl"),
        [(t.get("disk_number") or 1, t.get("track_position") or i + 1, t.get("title"), t.get("duration"),
          f"deezer:{t.get('id')}", [(t.get("artist") or {}).get("name")]) for i, t in enumerate(tracks)],
        a.get("nb_tracks"))


def deezer_search_track(title, artist):
    q = f"track:{_dz_q(title)}" + (f" artist:{_dz_q(artist)}" if artist else "")
    data = _http_get(f"{DZ}/search/track", {"q": q, "limit": 10}) or {}
    return [{"id": f"deezer:{t['id']}", "title": t.get("title"), "artist": (t.get("artist") or {}).get("name"),
             "length": t.get("duration"), "album_id": f"deezer:{(t.get('album') or {}).get('id')}"}
            for t in data.get("data", []) if (t.get("album") or {}).get("id")]


def deezer_artist(name, album_titles):
    """Artist photo, only if the Deezer artist with this name has one of our albums (avoids same-name mix-ups)."""
    from .metadata import sim
    data = _http_get(f"{DZ}/search/artist", {"q": name, "limit": 5}) or {}
    for a in data.get("data", []):
        if sim(a.get("name"), name) < 0.95:
            continue
        pic = a.get("picture_xl") or ""
        if not pic or "/artist//" in pic:  # Deezer's "no picture" placeholder
            continue
        albums = (_http_get(f"{DZ}/artist/{a['id']}/albums", {"limit": 100}) or {}).get("data", [])
        if not album_titles or any(sim(x.get("title"), t) > 0.85 for x in albums for t in album_titles):
            return {"image": pic, "bio": None, "source": "deezer"}
    return None


# ------------------------------------------------------------------ Apple Music / iTunes (itunes.apple.com)
IT = "https://itunes.apple.com"


def _it_title(name):
    """'Get Lucky - Single' -> ('Get Lucky', 'Single')"""
    m = re.match(r"^(.*?) - (Single|EP)$", name or "")
    return (m.group(1), m.group(2)) if m else (name, "Album")


def _it_art(url):
    return re.sub(r"/\d+x\d+bb\.", "/1200x1200bb.", url) if url else None


def _it_label(copyright_):
    m = re.search(r"(?:℗|\(P\)|©)\s*(?:\d{4}\s*)?(.+)", copyright_ or "")
    return m.group(1).strip() if m else None


def itunes_search_albums(title, artist):
    data = _http_get(f"{IT}/search", {"term": f"{artist or ''} {title}".strip(), "entity": "album", "limit": 15}) or {}
    out = []
    for i, a in enumerate(data.get("results", [])):
        t, kind = _it_title(a.get("collectionName"))
        out.append(_candidate(f"itunes:{a['collectionId']}", t, [a.get("artistName")], a.get("trackCount"),
                              (a.get("releaseDate") or "")[:10] or None, i, kind,
                              {"_cover_url": _it_art(a.get("artworkUrl100"))}))
    return out


def itunes_album(collection_id):
    data = _http_get(f"{IT}/lookup", {"id": collection_id, "entity": "song", "limit": 300}) or {}
    results = data.get("results", [])
    coll = next((r for r in results if r.get("wrapperType") == "collection"), None)
    if not coll:
        return None
    title, kind = _it_title(coll.get("collectionName"))
    songs = [r for r in results if r.get("wrapperType") == "track"]
    return _release(
        f"itunes:{coll['collectionId']}", title, [coll.get("artistName")], (coll.get("releaseDate") or "")[:10] or None,
        kind, coll.get("artistName", "").lower() == "various artists", _it_label(coll.get("copyright")),
        coll.get("primaryGenreName"), _it_art(coll.get("artworkUrl100")),
        [(s.get("discNumber") or 1, s.get("trackNumber"), s.get("trackName"), (s.get("trackTimeMillis") or 0) / 1000,
          f"itunes:{s.get('trackId')}", [s.get("artistName")]) for s in songs],
        coll.get("trackCount"))


def itunes_search_track(title, artist):
    data = _http_get(f"{IT}/search", {"term": f"{artist or ''} {title}".strip(), "entity": "song", "limit": 10}) or {}
    return [{"id": f"itunes:{s['trackId']}", "title": s.get("trackName"), "artist": s.get("artistName"),
             "length": (s.get("trackTimeMillis") or 0) / 1000, "album_id": f"itunes:{s.get('collectionId')}"}
            for s in data.get("results", []) if s.get("collectionId")]


# ------------------------------------------------------------------ YouTube Music (unofficial, via ytmusicapi)
_ytm = None


def _yt():
    global _ytm
    if _ytm is None:
        from ytmusicapi import YTMusic
        _ytm = YTMusic()
    from .metadata import _throttle
    _throttle("music.youtube.com")
    return _ytm


def _yt_thumb(thumbs):
    if not thumbs:
        return None
    url = max(thumbs, key=lambda t: t.get("width") or 0).get("url")
    return re.sub(r"=w\d+-h\d+", "=w1200-h1200", url) if url else None


def _yt_call(fn, *args, **kwargs):
    from . import ratelimit
    from .metadata import Offline, _throttle
    _throttle("music.youtube.com")  # same pacing as every other source (raises SourceBusy while it rests)
    try:
        result = fn(*args, **kwargs)
        ratelimit.ok("music.youtube.com")
        return result
    except Exception as exc:  # ytmusicapi raises plain exceptions for network trouble too
        if "Connection" in type(exc).__name__ or "Timeout" in type(exc).__name__:
            raise Offline(str(exc))
        text = str(exc)
        if any(code in text for code in ("429", "403", "Too Many", "unusual traffic")):
            rest = ratelimit.slowed_down("music.youtube.com", None, text[:80])
            log.info("YouTube Music asked us to slow down; resting it for %s", ratelimit.fmt_wait(rest))
        else:
            log.info("YouTube Music lookup failed: %s", exc)
        return None


def youtube_search_albums(title, artist):
    res = _yt_call(_yt().search, f"{artist or ''} {title}".strip(), filter="albums", limit=10) or []
    return [_candidate(f"ytm:{r['browseId']}", r.get("title"), [a.get("name") for a in r.get("artists") or []], 0,
                       r.get("year"), i, r.get("type") if r.get("type") in ("Single", "EP") else "Album",
                       {"_cover_url": _yt_thumb(r.get("thumbnails"))})
            for i, r in enumerate(res) if r.get("browseId")]


def _yt_seconds(t):
    if t.get("duration_seconds"):
        return t["duration_seconds"]
    parts = [int(p) for p in str(t.get("duration") or "").split(":") if p.isdigit()]
    secs = 0
    for p in parts:
        secs = secs * 60 + p
    return secs or None


def youtube_album(browse_id):
    a = _yt_call(_yt().get_album, browse_id)
    if not a:
        return None
    artists = [x.get("name") for x in a.get("artists") or []]
    year = str(a.get("year")) if a.get("year") else None
    tracks = [(1, t.get("trackNumber") or i + 1, t.get("title"), _yt_seconds(t), f"ytm:{t.get('videoId') or i}",
               [x.get("name") for x in t.get("artists") or []]) for i, t in enumerate(a.get("tracks") or [])]
    kind = a.get("type") if a.get("type") in ("Single", "EP") else "Album"
    return _release(f"ytm:{browse_id}", a.get("title"), artists, year, kind,
                    any((n or "").lower() == "various artists" for n in artists), None, None,
                    _yt_thumb(a.get("thumbnails")), tracks, a.get("trackCount"))


def youtube_search_track(title, artist):
    res = _yt_call(_yt().search, f"{artist or ''} {title}".strip(), filter="songs", limit=10) or []
    return [{"id": f"ytm:{r.get('videoId')}", "title": r.get("title"),
             "artist": ", ".join(a.get("name") for a in r.get("artists") or []),
             "length": r.get("duration_seconds"), "album_id": f"ytm:{(r.get('album') or {}).get('id')}"}
            for r in res if (r.get("album") or {}).get("id")]


def youtube_artist(name, album_titles):
    from .metadata import sim
    res = _yt_call(_yt().search, name, filter="artists", limit=5) or []
    for r in res:
        if sim(r.get("artist") or r.get("title"), name) < 0.95 or not r.get("browseId"):
            continue
        info = _yt_call(_yt().get_artist, r["browseId"]) or {}
        albums = ((info.get("albums") or {}).get("results") or []) + ((info.get("singles") or {}).get("results") or [])
        if album_titles and albums and not any(sim(x.get("title"), t) > 0.85 for x in albums for t in album_titles):
            continue
        img = _yt_thumb(info.get("thumbnails") or r.get("thumbnails"))
        if img:
            return {"image": img, "bio": (info.get("description") or "").strip() or None, "source": "youtube"}
    return None


# ------------------------------------------------------------------ dispatch
SEARCH_ALBUMS = {"deezer": deezer_search_albums, "itunes": itunes_search_albums, "youtube": youtube_search_albums}
SEARCH_TRACKS = {"deezer": deezer_search_track, "itunes": itunes_search_track, "youtube": youtube_search_track}
ARTISTS = {"deezer": deezer_artist, "youtube": youtube_artist}


def get_album(release_id: str):
    src = source_of(release_id)
    raw = release_id.split(":", 1)[1]
    return {"deezer": deezer_album, "itunes": itunes_album, "youtube": youtube_album}[src](raw)


def web_url(release_id: str | None) -> str | None:
    if not release_id:
        return None
    src, raw = source_of(release_id), release_id.split(":", 1)[-1]
    return {"musicbrainz": f"https://musicbrainz.org/release/{release_id}", "deezer": f"https://www.deezer.com/album/{raw}",
            "itunes": f"https://music.apple.com/album/{raw}", "youtube": f"https://music.youtube.com/browse/{raw}"}[src]
