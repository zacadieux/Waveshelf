"""Songs flagged by listeners as wrong (title, artist, album, artwork, audio…).

Every change rewrites a plain-text list on the server (FLAG_FILE, default <data>/flagged-songs.txt) so you
can open it next to your music folder and fix the files. A flag closes itself when the file's tags change
(you fixed it) or the file disappears; admins can also mark flags fixed in Settings.
"""
import logging
import os
import threading
import time

from . import config, db

log = logging.getLogger("waveshelf.flags")

REASONS = {
    "title": "Wrong song title",
    "artist": "Wrong artist",
    "album": "Wrong album or track number",
    "artwork": "Wrong or missing artwork",
    "audio": "Audio problem (skips, cuts off, wrong song plays)",
    "duplicate": "Duplicate song",
    "other": "Something else",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS song_flags (
    id INTEGER PRIMARY KEY,
    track_id INTEGER REFERENCES tracks(id) ON DELETE SET NULL,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    username TEXT,
    reason TEXT NOT NULL,
    note TEXT,
    path TEXT NOT NULL,
    shown TEXT,          -- what Waveshelf showed: "Title — Artist — Album"
    tags TEXT,           -- the file's own tags when it was flagged (to notice when they're fixed)
    created INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',   -- open | fixed
    closed INTEGER,
    closed_note TEXT
);
CREATE INDEX IF NOT EXISTS idx_flags_open ON song_flags(status, track_id);
"""
_write_lock = threading.Lock()


def init(conn):
    conn.executescript(SCHEMA)


def _track(conn, track_id: int):
    return conn.execute(
        """SELECT t.id, t.path, t.title, COALESCE(t.artist_credit, a.name) AS artist, al.title AS album,
                  t.tag_title, t.tag_artist, t.tag_album
           FROM tracks t JOIN artists a ON a.id=t.artist_id JOIN albums al ON al.id=t.album_id WHERE t.id=?""",
        (track_id,)).fetchone()


def _tags(t) -> str:
    return " | ".join(x or "" for x in (t["tag_title"], t["tag_artist"], t["tag_album"]))


def flag(track_id: int, user: dict, reason: str, note: str | None) -> dict:
    if reason not in REASONS:
        raise ValueError("Pick what's wrong with the song")
    note = (note or "").strip()[:500] or None
    with db.session() as conn:
        t = _track(conn, track_id)
        if not t:
            raise LookupError("Song not found")
        shown = f"{t['title']} — {t['artist']} — {t['album']}"
        row = conn.execute("SELECT id FROM song_flags WHERE track_id=? AND user_id=? AND status='open'",
                           (track_id, user["id"])).fetchone()
        if row:  # one open flag per person per song: update it
            conn.execute("UPDATE song_flags SET reason=?, note=?, shown=?, created=? WHERE id=?",
                         (reason, note, shown, int(time.time()), row["id"]))
            fid = row["id"]
        else:
            fid = conn.execute(
                "INSERT INTO song_flags(track_id, user_id, username, reason, note, path, shown, tags, created) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (track_id, user["id"], user["username"], reason, note, t["path"], shown, _tags(t), int(time.time()))).lastrowid
    write_file()
    return {"id": fid, "reason": reason, "note": note}


def unflag(track_id: int, user_id: int) -> bool:
    with db.session() as conn:
        n = conn.execute("DELETE FROM song_flags WHERE track_id=? AND user_id=? AND status='open'",
                         (track_id, user_id)).rowcount
    if n:
        write_file()
    return bool(n)


def mine(user_id: int) -> dict:
    with db.session() as conn:
        return {r["track_id"]: {"reason": r["reason"], "note": r["note"]} for r in conn.execute(
            "SELECT track_id, reason, note FROM song_flags WHERE user_id=? AND status='open' AND track_id IS NOT NULL",
            (user_id,))}


def close(flag_ids: list[int], why: str = "Marked fixed") -> int:
    if not flag_ids:
        return 0
    with db.session() as conn:
        n = conn.execute(f"UPDATE song_flags SET status='fixed', closed=?, closed_note=? WHERE status='open' AND id IN "
                         f"({','.join('?' * len(flag_ids))})", (int(time.time()), why, *flag_ids)).rowcount
    write_file()
    return n


def open_flags() -> list[dict]:
    with db.session() as conn:
        return [dict(r) for r in conn.execute(
            """SELECT f.id, f.track_id, f.username, f.reason, f.note, f.path, f.shown, f.created,
                      t.title, COALESCE(t.artist_credit, a.name) AS artist, al.title AS album, al.id AS album_id
               FROM song_flags f LEFT JOIN tracks t ON t.id=f.track_id
               LEFT JOIN artists a ON a.id=t.artist_id LEFT JOIN albums al ON al.id=t.album_id
               WHERE f.status='open' ORDER BY f.created DESC""")]


def tidy():
    """After a scan: close flags whose file is gone, or whose tags changed since it was flagged (fixed)."""
    closed = []
    with db.session() as conn:
        for f in conn.execute("SELECT id, track_id, tags FROM song_flags WHERE status='open'").fetchall():
            t = _track(conn, f["track_id"]) if f["track_id"] else None
            if t is None:
                closed.append((f["id"], "The file was removed or renamed"))
            elif f["tags"] is not None and _tags(t) != f["tags"]:
                closed.append((f["id"], "The file's tags were changed"))
        for fid, why in closed:
            conn.execute("UPDATE song_flags SET status='fixed', closed=?, closed_note=? WHERE id=?",
                         (int(time.time()), why, fid))
    if closed:
        log.info("Closed %d flagged songs that were fixed", len(closed))
    write_file()


def write_file():
    """Rewrite the text list of open flags (one entry per song)."""
    flags = open_flags()
    by_song: dict = {}
    for f in flags:
        by_song.setdefault(f["track_id"] or f["path"], []).append(f)
    stamp = time.strftime("%Y-%m-%d %H:%M")
    lines = [f"Waveshelf: flagged songs ({len(by_song)} to fix), updated {stamp}",
             "",
             "Each song below was flagged by a listener. Fix the file (tags, artwork, or replace it), then",
             "rescan; the flag clears itself when the file's tags change, or mark it fixed in Settings.",
             "Paths are as Waveshelf sees them: in Docker, /music is the folder set as MUSIC_PATH.",
             ""]
    for n, entries in enumerate(by_song.values(), 1):
        f = entries[0]
        name = f["title"] or os.path.basename(f["path"])
        lines.append(f"{n}. {name}" + (f" by {f['artist']}" if f["artist"] else ""))
        lines.append(f"   File: {f['path']}")
        if f["shown"]:
            lines.append(f"   Shown as: {f['shown']}")
        for e in entries:
            when = time.strftime("%Y-%m-%d", time.localtime(e["created"]))
            note = f": {e['note']}" if e["note"] else ""
            lines.append(f"   - {REASONS.get(e['reason'], e['reason'])}{note}  ({e['username'] or 'someone'}, {when})")
        lines.append("")
    if not by_song:
        lines.append("Nothing flagged right now.")
    text = "\n".join(lines) + "\n"
    path = config.FLAG_FILE
    with _write_lock:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, path)
        except OSError as exc:
            log.warning("Couldn't write %s: %s", path, exc)
    return text
