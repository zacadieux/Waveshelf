"""Hand-edited song details (title, artist, album, numbers, year, genre).

Music folders are mounted read-only, so edits are kept in the database, keyed by the file's path, and
re-applied after every scan. Online lookups leave edited songs alone. "Use the file's tags" removes the
edit and reads the file again.
"""
import json
import os
import shutil
import time

from . import cleanup, config, db

FIELDS = ("title", "artist", "album", "album_artist", "track_no", "disc_no", "year", "genre")
SCHEMA = """
CREATE TABLE IF NOT EXISTS track_edits (
    path TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    username TEXT,
    updated INTEGER NOT NULL
);
"""


def init(conn):
    conn.executescript(SCHEMA)


def _clean(fields: dict) -> dict:
    out = {}
    for k in FIELDS:
        if k not in fields:
            continue
        v = fields[k]
        if k in ("track_no", "disc_no", "year"):
            try:
                v = int(v) if v not in (None, "") else None
            except (TypeError, ValueError):
                raise ValueError(f"{k.replace('_no', ' number').replace('_', ' ').capitalize()} must be a number")
            if v is not None and not (0 < v < (3000 if k == "year" else 1000)):
                raise ValueError(f"{k.replace('_', ' ')} is out of range")
        else:
            v = " ".join(str(v).split())[:300] if v not in (None, "") else None
        out[k] = v
    if "title" in out and not out["title"]:
        raise ValueError("The title can't be empty")
    if "artist" in out and not out["artist"]:
        raise ValueError("The artist can't be empty")
    return out


def has(conn, track_id: int) -> bool:
    return conn.execute("SELECT 1 FROM track_edits e JOIN tracks t ON t.path=e.path WHERE t.id=?",
                        (track_id,)).fetchone() is not None


def get(conn, track_id: int) -> dict:
    row = conn.execute("SELECT e.data, e.username, e.updated FROM track_edits e JOIN tracks t ON t.path=e.path "
                       "WHERE t.id=?", (track_id,)).fetchone()
    return {"fields": json.loads(row["data"]), "by": row["username"], "updated": row["updated"]} if row else {}


def _artist(conn, name: str) -> int:
    row = conn.execute("SELECT id FROM artists WHERE name=? COLLATE NOCASE ORDER BY id LIMIT 1", (name,)).fetchone()
    return row["id"] if row else conn.execute("INSERT INTO artists(name, sort_name) VALUES(?,?)",
                                              (name, db.sort_key_text(name))).lastrowid


def _album(conn, title: str, artist_id: int, like_album: int) -> int:
    row = conn.execute("SELECT id FROM albums WHERE title=? COLLATE NOCASE AND artist_id=? ORDER BY id LIMIT 1",
                       (title, artist_id)).fetchone()
    if row:
        return row["id"]
    old = conn.execute("SELECT * FROM albums WHERE id=?", (like_album,)).fetchone()
    cover = None
    if old and old["cover_path"] and os.path.exists(old["cover_path"]):  # take the artwork along (a copy:
        cover = old["cover_path"] + f".e{int(time.time() * 1000)}"         # the old album may be removed)
        try:
            shutil.copyfile(old["cover_path"], cover)
        except OSError:
            cover = None
    return conn.execute("INSERT INTO albums(title, sort_title, artist_id, year, added_at, cover_path, mb_status) "
                        "VALUES(?,?,?,?,?,?, 'manual')",
                        (title, db.sort_key_text(title), artist_id, old["year"] if old else None,
                         old["added_at"] if old else int(time.time()), cover)).lastrowid


def apply(conn, track_id: int, fields: dict):
    """Apply edited fields to one song (moving it to another artist/album if those changed)."""
    t = conn.execute("""SELECT t.*, al.title AS album_title, aa.name AS album_artist_name
                        FROM tracks t JOIN albums al ON al.id=t.album_id JOIN artists aa ON aa.id=al.artist_id
                        WHERE t.id=?""", (track_id,)).fetchone()
    if not t:
        return
    sets = {}
    if fields.get("title"):
        sets["title"] = fields["title"]
    artist_id = t["artist_id"]
    if fields.get("artist"):
        main = cleanup.primary_artist(fields["artist"]) or fields["artist"]
        artist_id = _artist(conn, main)
        sets["artist_id"] = artist_id
        sets["artist_credit"] = fields["artist"] if fields["artist"].lower() != main.lower() else None
    if fields.get("album") or fields.get("album_artist"):
        album_title = fields.get("album") or t["album_title"]
        album_artist = fields.get("album_artist") or (
            t["album_artist_name"] if not fields.get("artist") or t["album_artist_name"] == "Various Artists"
            else cleanup.primary_artist(fields["artist"]) or fields["artist"])
        sets["album_id"] = _album(conn, album_title, _artist(conn, album_artist), t["album_id"])
    for k in ("track_no", "disc_no", "year", "genre"):
        if k in fields:
            sets[k] = fields[k]
    sets["mb_status"] = "manual"  # online lookups leave it alone
    conn.execute(f"UPDATE tracks SET {', '.join(k + '=?' for k in sets)} WHERE id=?", (*sets.values(), track_id))


def save(track_id: int, fields: dict, username: str) -> dict:
    fields = _clean(fields)
    with db.session() as conn:
        t = conn.execute("SELECT path FROM tracks WHERE id=?", (track_id,)).fetchone()
        if not t:
            raise LookupError("Song not found")
        current = get(conn, track_id).get("fields", {})
        # an emptied number/year/genre means "none"; an emptied album keeps the current one
        merged = {k: v for k, v in {**current, **fields}.items()
                  if v is not None or k in ("track_no", "disc_no", "year", "genre")}
        conn.execute("INSERT OR REPLACE INTO track_edits(path, data, username, updated) VALUES(?,?,?,?)",
                     (t["path"], json.dumps(merged), username, int(time.time())))
        apply(conn, track_id, merged)
        _tidy(conn)
        # anything flagged on this song has now been dealt with
        conn.execute("UPDATE song_flags SET status='fixed', closed=?, closed_note=? WHERE track_id=? AND status='open'",
                     (int(time.time()), f"Details edited by {username}", track_id))
    from . import flags, mixes
    flags.write_file()
    mixes.forget()
    return merged


def reset(track_id: int):
    """Forget the edit and read the file's own tags again."""
    from . import scanner
    with db.session() as conn:
        t = conn.execute("SELECT path FROM tracks WHERE id=?", (track_id,)).fetchone()
        if not t:
            raise LookupError("Song not found")
        conn.execute("DELETE FROM track_edits WHERE path=?", (t["path"],))
        conn.execute("UPDATE tracks SET mb_status=NULL WHERE id=?", (track_id,))
    scanner.rescan_file(t["path"])


def reapply(conn) -> int:
    """After a scan: put every edit back (a re-read file gets its file tags first)."""
    n = 0
    for row in conn.execute("SELECT t.id, e.data FROM track_edits e JOIN tracks t ON t.path=e.path").fetchall():
        apply(conn, row["id"], json.loads(row["data"]))
        n += 1
    return n


def _tidy(conn):
    for row in conn.execute("SELECT id, cover_path FROM albums WHERE id NOT IN (SELECT DISTINCT album_id FROM tracks)").fetchall():
        if row["cover_path"] and os.path.exists(row["cover_path"]) and row["cover_path"].startswith(config.COVER_DIR + os.sep):
            try:
                os.remove(row["cover_path"])
            except OSError:
                pass
        conn.execute("DELETE FROM albums WHERE id=?", (row["id"],))
    conn.execute("DELETE FROM artists WHERE id NOT IN (SELECT artist_id FROM tracks) AND id NOT IN (SELECT artist_id FROM albums)")
