"""Duplicate files: the same song more than once in your music folders.

After each scan, Waveshelf looks for
  * identical files (same bytes), anywhere; and
  * the same song by the same artist with the same length (within 2 seconds), either in the same album or
    as a loose copy (a file in "Downloads", "Singles"… or with no album tag) of a song you already have.
    The same song on two real albums (say the album and a "Greatest Hits") is kept twice on purpose.

Files named like another file in the same folder plus "(1)", "(2)", " - Copy"… are always duplicates,
and the one without the suffix is kept.

Otherwise the best copy stays: a properly tagged one over a loose one, lossless (FLAC, WAV…) over lossy, then the
bigger file. Likes, playlists, play history and flags move to it. The other copies are hidden from the
library and skipped by later scans. Nothing is ever deleted from disk. If the copy that was kept goes
away, the hidden one comes back on the next scan.
"""
import hashlib
import logging
import os
import re
import time

from . import config, db

log = logging.getLogger("waveshelf.dedupe")
# "Song (1).mp3", "Song(2).flac", "Song - Copy.mp3", "Song copy 2.mp3": a copy of "Song.*" in the same folder
COPY_NAME = re.compile(r"^(?P<base>.+?)(?:\s*\((?P<n>\d{1,3})\)|\s+-\s+copy(?:\s*\((?P<c>\d{1,3})\))?|\s+copy(?:\s+(?P<c2>\d{1,3}))?)$", re.I)
LOSSLESS = {"flac", "wav", "aif", "aiff", "ape", "wv", "alac"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS duplicate_files (
    path TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime INTEGER NOT NULL,
    kept_track_id INTEGER,
    kept_path TEXT NOT NULL,
    reason TEXT NOT NULL,      -- identical | same-song
    found INTEGER NOT NULL
);
"""


def init(conn):
    conn.executescript(SCHEMA)
    # Fingerprints of files that had to be compared, so unchanged files aren't read again on every scan.
    conn.execute("CREATE TABLE IF NOT EXISTS file_hashes (path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, sha1 TEXT)")


def skipped(conn) -> dict[str, tuple[int, int]]:
    """Hidden duplicates: path -> (size, mtime). Scans skip these while they're unchanged."""
    return {r["path"]: (r["size"], r["mtime"]) for r in conn.execute("SELECT path, size, mtime FROM duplicate_files")}


def forget(conn, path: str):
    conn.execute("DELETE FROM duplicate_files WHERE path=?", (path,))


def release_orphans(conn) -> int:
    """Hidden copies whose kept copy is gone come back (they'll be read on the next scan)."""
    return conn.execute("DELETE FROM duplicate_files WHERE kept_track_id IS NULL OR kept_track_id NOT IN "
                        "(SELECT id FROM tracks)").rowcount


def _cached_hash(conn, t) -> str | None:
    row = conn.execute("SELECT size, mtime, sha1 FROM file_hashes WHERE path=?", (t["path"],)).fetchone()
    if row and row[0] == t["size"] and row[1] == t["mtime"]:
        return row[2]
    digest = _hash(t["path"])
    if digest:
        conn.execute("INSERT OR REPLACE INTO file_hashes(path,size,mtime,sha1) VALUES(?,?,?,?)",
                     (t["path"], t["size"], t["mtime"], digest))
    return digest


def _hash(path: str) -> str | None:
    h = hashlib.sha1()
    try:
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                h.update(block)
    except OSError:
        return None
    return h.hexdigest()


def _keep_score(t) -> tuple:
    return (0 if t["album_from_folder"] else 1, 1 if (t["format"] or "") in LOSSLESS else 0,
            1 if t["mb_recording_id"] else 0, t["size"] or 0, -t["id"])


def _copy_rank(t) -> tuple[str, int] | None:
    """('folder/song', 0) for "Song.mp3", ('folder/song', 1) for "Song (1).mp3"; None for other names."""
    folder, name = os.path.split(t["path"])
    stem = os.path.splitext(name)[0].strip()
    m = COPY_NAME.match(stem)
    if m:
        n = m.group("n") or m.group("c") or m.group("c2")
        return os.path.join(folder, m.group("base").strip().lower()), int(n) if n else 1
    return os.path.join(folder, stem.lower()), 0


def _groups(conn) -> list[tuple[list, str, int | None]]:
    """[(copies, reason, id to keep or None to pick the best copy)]"""
    tracks = [dict(r) for r in conn.execute(
        "SELECT id, path, title, artist_id, album_id, duration, size, mtime, format, album_from_folder, "
        "mb_recording_id FROM tracks")]
    groups, used = [], set()

    # 0. Copies by name: "Song (1).mp3" next to "Song.mp3" is always a duplicate; the plain name is kept.
    by_name: dict[str, list] = {}
    for t in tracks:
        rank = _copy_rank(t)
        by_name.setdefault(rank[0], []).append((rank[1], t))
    for same in by_name.values():
        if len(same) > 1 and any(r for r, _ in same):
            same.sort(key=lambda x: (x[0], -_keep_score(x[1])[1]))
            group = [t for _, t in same]
            groups.append((group, "copy-name", group[0]["id"]))
            used.update(t["id"] for t in group[1:])  # the kept file still takes part in the checks below

    # 1. Identical files: same size first (cheap), then the same bytes.
    by_size: dict[tuple, list] = {}
    for t in tracks:
        if t["size"]:  # identical files also have identical lengths: only those get read and compared
            by_size.setdefault((t["size"], round(t["duration"] or 0)), []).append(t)
    for same in by_size.values():
        same = [t for t in same if t["id"] not in used]
        if len(same) < 2:
            continue
        by_hash: dict[str, list] = {}
        for t in same:
            digest = _cached_hash(conn, t)
            if digest:
                by_hash.setdefault(digest, []).append(t)
        for g in by_hash.values():
            if len(g) > 1:
                groups.append((g, "identical", None))
                best = max(g, key=_keep_score)
                used.update(t["id"] for t in g if t is not best)

    # 2. The same song: same artist + title, length within 2 s, same album or a loose copy.
    by_song: dict[tuple, list] = {}
    for t in tracks:
        if t["id"] in used or not t["duration"]:
            continue
        key = (t["artist_id"], db.fold(t["title"]))
        if key[1]:
            by_song.setdefault(key, []).append(t)
    for same in by_song.values():
        if len(same) < 2:
            continue
        same.sort(key=lambda t: t["duration"])
        cluster = [same[0]]
        for t in same[1:] + [None]:
            if t is not None and t["duration"] - cluster[-1]["duration"] <= 2:
                cluster.append(t)
                continue
            # Inside a cluster, two copies on different real albums are both kept.
            if len(cluster) > 1:
                best_real = {}
                for c in cluster:
                    if not c["album_from_folder"]:
                        best_real.setdefault(c["album_id"], []).append(c)
                loose = [c for c in cluster if c["album_from_folder"]]
                if len(best_real) <= 1:
                    groups.append((cluster, "same-song", None))           # one real album (or none) + loose copies
                else:
                    for g in best_real.values():                    # several real albums: dedupe inside each
                        if len(g) > 1:
                            groups.append((g, "same-song", None))
                    if loose:                                       # loose copies join the best real copy
                        best = max((c for c in cluster if not c["album_from_folder"]), key=_keep_score)
                        groups.append(([best] + loose, "same-song", None))
            cluster = [t] if t is not None else []
    return groups


def run(conn) -> int:
    """Find duplicates and hide all but the best copy of each. Returns how many copies were hidden."""
    if not config.HIDE_DUPLICATES:
        return 0
    hidden = 0
    now = int(time.time())
    for group, reason, keep_id in _groups(conn):
        keep = next((t for t in group if t["id"] == keep_id), None) or max(group, key=_keep_score)
        for t in group:
            if t["id"] == keep["id"] or not conn.execute("SELECT 1 FROM tracks WHERE id=?", (t["id"],)).fetchone():
                continue
            _merge(conn, t["id"], keep["id"])
            # copies already hidden behind this one now point at the copy that's kept
            conn.execute("UPDATE duplicate_files SET kept_track_id=?, kept_path=? WHERE kept_track_id=?",
                         (keep["id"], keep["path"], t["id"]))
            conn.execute("INSERT OR REPLACE INTO duplicate_files(path, size, mtime, kept_track_id, kept_path, reason, found) "
                         "VALUES(?,?,?,?,?,?,?)", (t["path"], t["size"] or 0, t["mtime"] or 0, keep["id"], keep["path"], reason, now))
            conn.execute("DELETE FROM tracks WHERE id=?", (t["id"],))
            hidden += 1
            log.info("Duplicate hidden: %s (keeping %s)", t["path"], keep["path"])
    return hidden


def _merge(conn, old: int, new: int):
    """Move everything that points at the hidden copy to the kept one."""
    conn.execute("INSERT OR IGNORE INTO likes(user_id, track_id, created) SELECT user_id, ?, created FROM likes WHERE track_id=?",
                 (new, old))
    conn.execute("UPDATE playlist_tracks SET track_id=? WHERE track_id=?", (new, old))
    conn.execute("UPDATE plays SET track_id=? WHERE track_id=?", (new, old))
    conn.execute("UPDATE song_flags SET track_id=? WHERE track_id=?", (new, old))


def listing(conn) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT path, kept_path, reason, found FROM duplicate_files ORDER BY kept_path, path")]


def restore_all(conn) -> int:
    """Stop hiding every duplicate (they come back on the next scan)."""
    return conn.execute("DELETE FROM duplicate_files").rowcount
