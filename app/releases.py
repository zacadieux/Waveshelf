"""New releases from the artists in your library.

Every so often (NEW_RELEASES_HOURS) each artist is looked up on Deezer, or Apple Music when Deezer
doesn't know them. An online artist is only trusted when it has at least one album or song that is
also in your library, so a different band with the same name never sneaks in. Recent albums, EPs and
singles that aren't in your library yet are saved as recommendations.
"""
import logging
import threading
import time
from datetime import date, timedelta

from . import cleanup, config, db, sources

log = logging.getLogger("waveshelf.releases")

DZ = "https://api.deezer.com"
IT = "https://itunes.apple.com"
TYPE_ORDER = {"album": 0, "ep": 1, "single": 2}
status = {"running": False, "checked": 0, "total": 0, "found": 0, "current": "", "finished": None, "error": None}
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS artist_links (
    artist_id INTEGER PRIMARY KEY REFERENCES artists(id) ON DELETE CASCADE,
    source TEXT,              -- 'deezer' | 'itunes' | NULL (not found online)
    source_id TEXT,
    checked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS new_releases (
    id INTEGER PRIMARY KEY,
    artist_id INTEGER NOT NULL REFERENCES artists(id) ON DELETE CASCADE,
    key TEXT NOT NULL,        -- folded title, so "Album (Deluxe)" and "Album" count once
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    title TEXT NOT NULL,
    release_type TEXT,
    release_date TEXT,
    cover_url TEXT,
    link TEXT,
    found_at INTEGER NOT NULL,
    UNIQUE (artist_id, key)
);
CREATE INDEX IF NOT EXISTS idx_new_releases_date ON new_releases(release_date);
CREATE TABLE IF NOT EXISTS release_hidden (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    release_id INTEGER NOT NULL REFERENCES new_releases(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, release_id)
);
"""


def init(conn):
    conn.executescript(SCHEMA)


def enabled() -> bool:
    return config.NEW_RELEASES and any(s in sources.enabled() for s in ("deezer", "itunes"))


def _key(title: str) -> str:
    return db.fold(cleanup.without_parens(title or "")) or db.fold(title)


def _owned(conn, artist_id: int) -> list[str]:
    """Folded titles of this artist's albums and songs that are already in the library."""
    titles = [r[0] for r in conn.execute("SELECT title FROM albums WHERE artist_id=?", (artist_id,))]
    titles += [r[0] for r in conn.execute("SELECT title FROM tracks WHERE artist_id=? LIMIT 400", (artist_id,))]
    return list({_key(t) for t in titles if t})


def _matches_any(title: str, owned: list[str]) -> bool:
    from difflib import SequenceMatcher
    from .metadata import sim
    k = _key(title)
    if not k:
        return False
    if k in owned:
        return True
    for o in owned:  # cheap upper bounds first; the full comparison only for close candidates
        if abs(len(o) - len(k)) > max(len(o), len(k)) * 0.2:
            continue
        m = SequenceMatcher(None, k, o)
        if m.real_quick_ratio() >= 0.9 and m.quick_ratio() >= 0.9 and sim(k, o) >= 0.9:
            return True
    return False


# ------------------------------------------------------------------ sources
def _deezer_releases(artist_id: str) -> list[dict]:
    data = sources._http_get(f"{DZ}/artist/{artist_id}/albums", {"limit": 100}) or {}
    out = []
    for a in data.get("data", []):
        kind = (a.get("record_type") or "album").lower()
        if kind == "compile":
            continue
        out.append({"source": "deezer", "source_id": str(a["id"]), "title": a.get("title") or "",
                    "type": kind if kind in TYPE_ORDER else "album", "date": a.get("release_date") or "",
                    "cover": a.get("cover_xl") or a.get("cover_big"), "link": a.get("link")})
    return out


def _deezer_find(name: str, owned: list[str]) -> tuple[str, list[dict]] | None:
    from .metadata import sim
    data = sources._http_get(f"{DZ}/search/artist", {"q": name, "limit": 5}) or {}
    for a in data.get("data", []):
        if sim(a.get("name"), name) < 0.95:
            continue
        releases = _deezer_releases(str(a["id"]))
        if any(_matches_any(r["title"], owned) for r in releases):
            return str(a["id"]), releases
    return None


def _itunes_releases(artist_id: str) -> list[dict]:
    data = sources._http_get(f"{IT}/lookup", {"id": artist_id, "entity": "album", "limit": 200, "sort": "recent"}) or {}
    out = []
    for a in data.get("results", []):
        if a.get("wrapperType") != "collection" or a.get("collectionType") == "Compilation":
            continue
        title, kind = sources._it_title(a.get("collectionName"))
        out.append({"source": "itunes", "source_id": str(a["collectionId"]), "title": title or "",
                    "type": {"Single": "single", "EP": "ep"}.get(kind, "album"),
                    "date": (a.get("releaseDate") or "")[:10], "cover": sources._it_art(a.get("artworkUrl100")),
                    "link": a.get("collectionViewUrl")})
    return out


def _itunes_find(name: str, owned: list[str]) -> tuple[str, list[dict]] | None:
    from .metadata import sim
    data = sources._http_get(f"{IT}/search", {"term": name, "entity": "musicArtist", "limit": 5,
                                              "country": config.PODCAST_COUNTRY}) or {}
    for a in data.get("results", []):
        if sim(a.get("artistName"), name) < 0.95:
            continue
        releases = _itunes_releases(str(a["artistId"]))
        if any(_matches_any(r["title"], owned) for r in releases):
            return str(a["artistId"]), releases
    return None


FIND = {"deezer": _deezer_find, "itunes": _itunes_find}
RELEASES = {"deezer": _deezer_releases, "itunes": _itunes_releases}


def tracks(source: str, source_id: str) -> list[dict]:
    """Songs of a release with 30-second previews: [{title, position, duration, preview}]."""
    if source == "deezer":
        data = sources._http_get(f"{DZ}/album/{source_id}/tracks", {"limit": 100}) or {}
        return [{"title": t.get("title"), "position": t.get("track_position") or i + 1, "duration": t.get("duration"),
                 "preview": t.get("preview") or None} for i, t in enumerate(data.get("data", []))]
    if source == "itunes":
        data = sources._http_get(f"{IT}/lookup", {"id": source_id, "entity": "song"}) or {}
        songs = [t for t in data.get("results", []) if t.get("wrapperType") == "track"]
        return [{"title": t.get("trackName"), "position": t.get("trackNumber"),
                 "duration": (t.get("trackTimeMillis") or 0) // 1000 or None, "preview": t.get("previewUrl")}
                for t in sorted(songs, key=lambda t: (t.get("discNumber") or 1, t.get("trackNumber") or 0))]
    return []


# ------------------------------------------------------------------ the check
def _artists(conn) -> list[dict]:
    from .metadata import _is_unknown
    due_before = int(time.time()) - int(config.NEW_RELEASES_HOURS * 3600 * 0.9)
    found = [dict(r) for r in conn.execute(
        """SELECT a.id, a.name, l.source, l.source_id, COALESCE(l.checked, 0) AS checked
           FROM artists a LEFT JOIN artist_links l ON l.artist_id = a.id
           WHERE a.id IN (SELECT artist_id FROM albums) AND COALESCE(l.checked, 0) < ?
           ORDER BY COALESCE(l.checked, 0)""", (due_before,))]
    return [a for a in found if not _is_unknown(a["name"]) and a["name"].lower() not in ("various artists", "va")]


def _check_artist(artist: dict) -> int:
    """Look one artist up; returns how many new releases were saved."""
    with db.session() as conn:
        owned = _owned(conn, artist["id"])
    order = [s for s in ("deezer", "itunes") if s in sources.enabled()]
    found = None
    if artist["source"] in RELEASES and artist["source"] in order:
        found = (artist["source"], artist["source_id"], RELEASES[artist["source"]](artist["source_id"]))
    elif not artist["checked"] or artist["source"] is None:
        # Not matched yet (or not found last time: look again now and then, the library may have grown)
        for src in order:
            hit = FIND[src](artist["name"], owned)
            if hit:
                found = (src, hit[0], hit[1])
                break
    now = int(time.time())
    today = date.today()
    oldest = (today - timedelta(days=config.NEW_RELEASE_DAYS)).isoformat()
    newest = (today + timedelta(days=90)).isoformat()  # announced, not out yet
    saved = 0
    with db.session() as conn:
        conn.execute("INSERT INTO artist_links(artist_id, source, source_id, checked) VALUES(?,?,?,?) "
                     "ON CONFLICT(artist_id) DO UPDATE SET source=excluded.source, source_id=excluded.source_id, "
                     "checked=excluded.checked",
                     (artist["id"], found[0] if found else None, found[1] if found else None, now))
        if not found:
            return 0
        best: dict[str, dict] = {}
        for r in found[2]:
            if not r["date"] or not (oldest <= r["date"] <= newest) or not r["title"]:
                continue
            if _matches_any(r["title"], owned):
                continue
            k = _key(r["title"])
            keep = best.get(k)
            if keep is None or (TYPE_ORDER.get(r["type"], 3), r["date"]) < (TYPE_ORDER.get(keep["type"], 3), keep["date"]):
                best[k] = r
        for k, r in best.items():
            cur = conn.execute("INSERT OR IGNORE INTO new_releases(artist_id, key, source, source_id, title, release_type, "
                               "release_date, cover_url, link, found_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (artist["id"], k, r["source"], r["source_id"], r["title"], r["type"], r["date"],
                                r["cover"], r["link"], now))
            saved += cur.rowcount
    return saved


def tidy(conn):
    """Forget releases that got too old, or that are now in the library."""
    oldest = (date.today() - timedelta(days=config.NEW_RELEASE_DAYS)).isoformat()
    conn.execute("DELETE FROM new_releases WHERE release_date < ?", (oldest,))
    owned: dict[int, list[str]] = {}
    for r in conn.execute("SELECT id, artist_id, title FROM new_releases").fetchall():
        if r["artist_id"] not in owned:
            owned[r["artist_id"]] = _owned(conn, r["artist_id"])
        if _matches_any(r["title"], owned[r["artist_id"]]):
            conn.execute("DELETE FROM new_releases WHERE id=?", (r["id"],))


def run(force: bool = False):
    """Check every artist that is due (all of them with force)."""
    from .metadata import Offline, Throttled
    if not enabled() or not _lock.acquire(blocking=False):
        return
    try:
        if force:
            with db.session() as conn:
                conn.execute("UPDATE artist_links SET checked = 0")
        with db.session() as conn:
            todo = _artists(conn)
        status.update(running=True, checked=0, total=len(todo), found=0, current="", error=None)
        for artist in todo:
            status["current"] = artist["name"]
            try:
                status["found"] += _check_artist(artist)
            except (Offline, Throttled) as exc:
                status["error"] = f"Stopped early: {exc}"
                log.info("New-release check paused: %s", exc)
                break
            except Exception as exc:
                log.warning("New-release check failed for %s: %s", artist["name"], exc)
            status["checked"] += 1
        with db.session() as conn:
            tidy(conn)
            db.set_meta(conn, "last_release_check", int(time.time()))
        log.info("New-release check: %d artists, %d new releases", status["checked"], status["found"])
    finally:
        status.update(running=False, current="", finished=int(time.time()))
        _lock.release()


def due(conn) -> bool:
    return enabled() and time.time() - int(db.get_meta(conn, "last_release_check", 0)) > config.NEW_RELEASES_HOURS * 3600
