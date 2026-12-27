"""SQLite storage and schema migrations."""
import logging
import re
import sqlite3
import threading
from contextlib import contextmanager

from . import config

log = logging.getLogger("waveshelf.db")
SCHEMA_VERSION = 2

# Columns shared by fresh installs and the v1 -> v2 migration.
ALBUMS_TABLE = """
CREATE TABLE {name} (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    sort_title TEXT,
    artist_id INTEGER NOT NULL REFERENCES artists(id),
    year INTEGER,
    release_date TEXT,
    release_type TEXT,
    secondary_types TEXT,
    label TEXT,
    genre TEXT,
    cover_path TEXT,
    cover_source TEXT,
    added_at INTEGER NOT NULL,
    mb_release_id TEXT,
    mb_release_group_id TEXT,
    mb_status TEXT,
    mb_checked INTEGER,
    mb_score REAL
)"""

ARTIST_COLUMNS = [
    ("sort_name", "TEXT"), ("mbid", "TEXT"), ("artist_type", "TEXT"), ("area", "TEXT"),
    ("begin_year", "INTEGER"), ("end_year", "INTEGER"), ("genres", "TEXT"), ("bio", "TEXT"),
    ("bio_url", "TEXT"), ("image_path", "TEXT"), ("info_status", "TEXT"), ("info_checked", "INTEGER"),
]
TRACK_COLUMNS = [
    ("lufs", "REAL"), ("loud_status", "TEXT"),  # loudness for volume leveling: from tags, or measured
    ("lead_trim", "REAL"), ("tail_trim", "REAL"),  # seconds of silence at the start / end (players skip them)
    ("tag_title", "TEXT"), ("tag_artist", "TEXT"), ("tag_album", "TEXT"), ("tag_albumartist", "TEXT"),
    ("tag_track_no", "INTEGER"), ("tag_disc_no", "INTEGER"), ("tag_year", "INTEGER"), ("tag_genre", "TEXT"),
    ("tag_mb_album_id", "TEXT"), ("tag_mb_track_id", "TEXT"), ("album_from_folder", "INTEGER DEFAULT 0"),
    ("mb_recording_id", "TEXT"), ("mb_status", "TEXT"), ("artist_credit", "TEXT"),
]
USER_COLUMNS = [("approved", "INTEGER NOT NULL DEFAULT 1"),
                ("request_auto", "INTEGER NOT NULL DEFAULT 0")]  # their music requests skip approval
ALBUM_COLUMNS = [("gaps_checked", "INTEGER")]
PODCAST_COLUMNS = [("kind", "TEXT DEFAULT 'rss'"), ("directory_id", "TEXT")]
SUBSCRIPTION_COLUMNS = [("auto_download", "INTEGER NOT NULL DEFAULT 0")]
EPISODE_COLUMNS = [("auto", "INTEGER NOT NULL DEFAULT 0"),  # 1 = downloaded by auto-download (managed by it)
                   ("chapters_url", "TEXT"), ("chapters", "TEXT")]  # chapter list link from the feed; the list itself (JSON)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    pw_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    created INTEGER NOT NULL,
    approved INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS artists (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
    {artist_cols}
);
CREATE TABLE IF NOT EXISTS artist_keys (
    name TEXT PRIMARY KEY,
    artist_id INTEGER NOT NULL REFERENCES artists(id) ON DELETE CASCADE
);
{albums};
CREATE TABLE IF NOT EXISTS album_keys (
    key TEXT PRIMARY KEY,
    album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS tracks (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    artist_id INTEGER NOT NULL REFERENCES artists(id),
    album_id INTEGER NOT NULL REFERENCES albums(id),
    track_no INTEGER,
    disc_no INTEGER,
    duration REAL,
    genre TEXT,
    year INTEGER,
    format TEXT,
    size INTEGER,
    mtime INTEGER,
    added_at INTEGER NOT NULL
    {track_cols}
);
CREATE TABLE IF NOT EXISTS likes (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    created INTEGER NOT NULL,
    PRIMARY KEY (user_id, track_id)
);
CREATE TABLE IF NOT EXISTS playlists (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    created INTEGER NOT NULL,
    updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS playlist_tracks (
    id INTEGER PRIMARY KEY,
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    added_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS plays (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    played_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS podcasts (
    id INTEGER PRIMARY KEY,
    feed_url TEXT NOT NULL UNIQUE,
    title TEXT,
    author TEXT,
    description TEXT,
    image_url TEXT,
    link TEXT,
    last_refresh INTEGER,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS subscriptions (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    podcast_id INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
    created INTEGER NOT NULL,
    PRIMARY KEY (user_id, podcast_id)
);
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY,
    podcast_id INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
    guid TEXT NOT NULL,
    title TEXT,
    description TEXT,
    audio_url TEXT,
    mime TEXT,
    pub_date INTEGER,
    duration REAL,
    image_url TEXT,
    local_path TEXT,
    download_status TEXT,
    UNIQUE(podcast_id, guid)
);
CREATE TABLE IF NOT EXISTS episode_progress (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    episode_id INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    position REAL NOT NULL DEFAULT 0,
    completed INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL,
    PRIMARY KEY (user_id, episode_id)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
""".format(
    artist_cols="".join(f",\n    {c} {t}" for c, t in ARTIST_COLUMNS),
    track_cols="".join(f",\n    {c} {t}" for c, t in TRACK_COLUMNS),
    albums=ALBUMS_TABLE.format(name="IF NOT EXISTS albums"),
)

INDEXES = """
CREATE INDEX IF NOT EXISTS idx_tracks_album ON tracks(album_id);
CREATE INDEX IF NOT EXISTS idx_tracks_artist ON tracks(artist_id);
CREATE INDEX IF NOT EXISTS idx_tracks_mbstatus ON tracks(mb_status);
CREATE INDEX IF NOT EXISTS idx_albums_artist ON albums(artist_id);
CREATE INDEX IF NOT EXISTS idx_albums_mbrel ON albums(mb_release_id);
CREATE INDEX IF NOT EXISTS idx_albums_mbstatus ON albums(mb_status);
CREATE INDEX IF NOT EXISTS idx_artists_mbid ON artists(mbid);
CREATE INDEX IF NOT EXISTS idx_pt_playlist ON playlist_tracks(playlist_id, position);
CREATE INDEX IF NOT EXISTS idx_plays_user ON plays(user_id, played_at, track_id);
CREATE INDEX IF NOT EXISTS idx_ep_podcast ON episodes(podcast_id, pub_date);
CREATE INDEX IF NOT EXISTS idx_albums_added ON albums(added_at);
CREATE INDEX IF NOT EXISTS idx_tracks_added ON tracks(added_at);
CREATE INDEX IF NOT EXISTS idx_plays_track ON plays(track_id);
CREATE INDEX IF NOT EXISTS idx_likes_user ON likes(user_id, created);
CREATE INDEX IF NOT EXISTS idx_pt_track ON playlist_tracks(track_id);
CREATE INDEX IF NOT EXISTS idx_progress_user ON episode_progress(user_id, updated);
CREATE INDEX IF NOT EXISTS idx_sessions_created ON sessions(created);
"""

ARTICLE_RE = re.compile(r"^(the|a|an)\s+(.+)$", re.I)


def sort_key_text(text: str) -> str:
    """'The Beatles' -> 'Beatles, The' (used until MusicBrainz supplies a proper sort name)."""
    text = (text or "").strip()
    m = ARTICLE_RE.match(text)
    return f"{m.group(2)}, {m.group(1)}" if m else text


# ------------------------------------------------------------------ search
import functools
import unicodedata

_PUNCT = re.compile(r"[^0-9a-z]+")
_N_AND = re.compile(r"(?<=[a-z0-9] )n(?= [a-z0-9])")


@functools.lru_cache(maxsize=50_000)
def fold(text: str | None) -> str:
    """'Beyoncé – Halo (Remix)' -> 'beyonce halo remix': lower case, no accents, no punctuation."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", text.replace("&", " and ").replace("$", "s"))
    text = text.encode("ascii", "ignore").decode().lower()
    text = _PUNCT.sub(" ", text).strip()
    return _N_AND.sub("and", text)  # "Guns N' Roses" = "guns and roses"


@functools.lru_cache(maxsize=256)
def _terms(query: str) -> tuple[str, tuple[str, ...]]:
    q = fold(query)
    return q, tuple(t for t in q.split() if t)


@functools.lru_cache(maxsize=60_000)
def _haystack(name, *others) -> tuple[str, str, str]:
    """A row's folded text, kept between searches (the library rarely changes)."""
    fname = fold(name)
    hay = " ".join([fname] + [fold(o) for o in others if o])
    return fname, hay, hay.replace(" ", "")


def search_score(query, name, *others) -> int:
    """0 if this row doesn't match. Every word of the query must appear somewhere (name, artist,
    album…), in any order, ignoring accents/punctuation ("acdc" finds "AC/DC"). Higher = better."""
    q, terms = _terms(query or "")
    if not terms:
        return 0
    fname, hay, squashed = _haystack(name, *others)
    for term in terms:
        if term not in hay and term not in squashed:
            return 0
    score = 1
    if fname == q or fname.replace(" ", "") == q.replace(" ", ""):
        score += 100
    elif fname.startswith(q):
        score += 60
    elif q in fname:
        score += 30
    if all(term in fname for term in terms):
        score += 15
    words = fname.split()
    score += sum(3 for term in terms if term in words)  # whole words beat partial ones
    for other in others[:1]:  # first "other" is the artist
        if other and fold(other) == q:
            score += 50
    return score


def _prepare(conn):
    conn.create_function("ws_score", -1, search_score, deterministic=True)
    conn.create_function("ws_fold", 1, fold, deterministic=True)
    return conn


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=30, check_same_thread=False)
    _prepare(conn)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    # WAL with synchronous=NORMAL is still safe from corruption, but a write no longer waits for the
    # disk to flush (a crash can lose at most the last moment's writes). A bigger page cache, memory-
    # mapped reads and in-memory temp tables speed up the big library queries.
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA cache_size=-32000")      # ~32 MB per connection
    conn.execute("PRAGMA mmap_size=268435456")    # up to 256 MB
    conn.execute("PRAGMA temp_store=MEMORY")
    return conn


_local = threading.local()


@contextmanager
def session():
    """A connection for this thread, reused across requests (opening SQLite + PRAGMAs each time adds up).
    Nested sessions share it; only the outermost one commits or rolls back."""
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = _local.conn = connect()
        _local.depth = 0
    _local.depth += 1
    try:
        yield conn
        if _local.depth == 1:
            conn.commit()
    except Exception:
        if _local.depth == 1:
            conn.rollback()
        raise
    finally:
        _local.depth -= 1


def _columns(conn, table):
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def _migrate_v1(conn):
    """v1 (first release) -> v2: lookup fields, raw tag columns, album/artist key tables."""
    log.info("Upgrading database to version 2 (online music info)")
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("BEGIN")
    have = _columns(conn, "artists")
    for col, typ in ARTIST_COLUMNS:
        if col not in have:
            conn.execute(f"ALTER TABLE artists ADD COLUMN {col} {typ}")
    for row in conn.execute("SELECT id, name FROM artists").fetchall():
        conn.execute("UPDATE artists SET sort_name=? WHERE id=?", (sort_key_text(row["name"]), row["id"]))
    conn.execute("CREATE TABLE IF NOT EXISTS artist_keys (name TEXT PRIMARY KEY, "
                 "artist_id INTEGER NOT NULL REFERENCES artists(id) ON DELETE CASCADE)")
    conn.execute("INSERT OR IGNORE INTO artist_keys(name, artist_id) SELECT name, id FROM artists")

    conn.execute(ALBUMS_TABLE.format(name="albums_v2"))
    conn.execute("INSERT INTO albums_v2(id, title, artist_id, year, cover_path, cover_source, added_at) "
                 "SELECT id, title, artist_id, year, cover_path, CASE WHEN cover_path IS NOT NULL THEN 'file' END, "
                 "added_at FROM albums")
    conn.execute("CREATE TABLE IF NOT EXISTS album_keys (key TEXT PRIMARY KEY, "
                 "album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE)")
    conn.execute("INSERT OR IGNORE INTO album_keys(key, album_id) "
                 "SELECT al.title || char(31) || a.name, al.id FROM albums al JOIN artists a ON a.id = al.artist_id")
    conn.execute("DROP TABLE albums")
    conn.execute("ALTER TABLE albums_v2 RENAME TO albums")
    for row in conn.execute("SELECT id, title FROM albums").fetchall():
        conn.execute("UPDATE albums SET sort_title=? WHERE id=?", (sort_key_text(row["title"]), row["id"]))

    have = _columns(conn, "tracks")
    for col, typ in TRACK_COLUMNS:
        if col not in have:
            conn.execute(f"ALTER TABLE tracks ADD COLUMN {col} {typ}")
    # The next scan fills the raw tag columns from the files themselves.
    conn.execute("INSERT INTO meta(key, value) VALUES('needs_full_scan', '1') "
                 "ON CONFLICT(key) DO UPDATE SET value='1'")
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    conn.commit()
    conn.execute("PRAGMA foreign_keys=ON")
    problems = conn.execute("PRAGMA foreign_key_check").fetchall()
    if problems:
        log.warning("Foreign key check after migration reported %d issue(s)", len(problems))


TAG_CLEANUP_VERSION = "3"


def _strip_upload_tags(conn):
    """Once per cleanup version: take '(Official Video)', '- Official Audio' and the like off the song and
    album titles already in the library (new and changed files are cleaned as they're scanned)."""
    if get_meta(conn, "upload_tag_cleanup") == TAG_CLEANUP_VERSION:
        return
    from . import cleanup
    hint = ("title GLOB '[0-9]*' OR title LIKE 'track%' OR title LIKE '%official%' OR title LIKE '%oficial%' OR title LIKE '%officiel%' OR title LIKE '%video%' "
            "OR title LIKE '%audio%' OR title LIKE '%lyric%' OR title LIKE '%visuali%' OR title LIKE '%letra%' "
            "OR title LIKE '% MV%' OR title LIKE '%M/V%' OR title LIKE '%HD%' OR title LIKE '%4K%' OR title LIKE '%explicit%'")
    changed = 0
    for table in ("tracks", "albums"):
        for row in conn.execute(f"SELECT id, title FROM {table} WHERE {hint}").fetchall():
            new = cleanup.strip_tags(row[1])
            if new and new != row[1]:
                conn.execute(f"UPDATE {table} SET title=? WHERE id=?", (new, row[0]))
                if table == "albums":
                    conn.execute("UPDATE albums SET sort_title=? WHERE id=?", (sort_key_text(new), row[0]))
                changed += 1
    set_meta(conn, "upload_tag_cleanup", TAG_CLEANUP_VERSION)
    # v3 stopped taking track numbers from file names: read every file again once to clear them
    set_meta(conn, "needs_full_scan", "1")
    if changed:
        log.info("Removed upload tags such as '(Official Video)' from %d titles", changed)


def init() -> None:
    import os
    for d in (config.DATA_DIR, config.COVER_DIR, config.PODCAST_DIR):
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    existing = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='albums'").fetchone()
    if existing and version < 2:
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        _migrate_v1(conn)
    conn.executescript(SCHEMA)
    for table, cols in (("users", USER_COLUMNS), ("artists", ARTIST_COLUMNS), ("tracks", TRACK_COLUMNS), ("albums", ALBUM_COLUMNS), ("podcasts", PODCAST_COLUMNS),
                        ("subscriptions", SUBSCRIPTION_COLUMNS), ("episodes", EPISODE_COLUMNS)):  # columns added in later versions
        have = _columns(conn, table)
        for col, typ in cols:
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    # Index layout changed in v2.2 (covering index for listening history).
    if conn.execute("SELECT sql FROM sqlite_master WHERE name='idx_plays_user'").fetchone() and \
            "track_id" not in conn.execute("SELECT sql FROM sqlite_master WHERE name='idx_plays_user'").fetchone()[0]:
        conn.execute("DROP INDEX idx_plays_user")
    conn.executescript(INDEXES)
    conn.execute("""CREATE TABLE IF NOT EXISTS playstate (
        user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        device_id TEXT, device TEXT, data TEXT NOT NULL, updated INTEGER NOT NULL)""")
    _strip_upload_tags(conn)
    from . import dedupe, edits, flags, lyrics, music_requests, podcast_recs, releases, scrobble, smart  # (imported here: they import this module)
    smart.init(conn)
    podcast_recs.init(conn)
    music_requests.init(conn)
    scrobble.init(conn)
    dedupe.init(conn)
    edits.init(conn)
    lyrics.init(conn)
    releases.init(conn)
    flags.init(conn)
    conn.execute("PRAGMA optimize")
    # v2.1: display titles are now cleaned of video-site clutter -> re-read every file once.
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    # v2.2: file names and folders are now used for untagged files -> re-read every file once.
    row = conn.execute("SELECT value FROM meta WHERE key='clean_titles'").fetchone()
    if row is None or row[0] != "2":
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('needs_full_scan', '1')")
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('clean_titles', '2')")
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    conn.close()


def get_meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn, key, value):
    conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)))
