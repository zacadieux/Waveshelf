"""Song lyrics for the "Now playing" view.

Looked up only when someone opens a song's lyrics, then saved:
  1. a .lrc file next to the song ("Song.lrc", timed or plain);
  2. lyrics stored in the file itself (ID3 USLT/SYLT-as-text, Vorbis LYRICS, MP4 ©lyr);
  3. LRCLIB (lrclib.net), a free lyrics database, paced like every other online source and matched on
     title, artist, album and length (within 2 s, so a different version doesn't get the wrong lyrics).
When nothing is found that is remembered too, and LRCLIB is asked again after LYRICS_RETRY_DAYS.
"""
import logging
import os
import re
import time

from . import config, db

log = logging.getLogger("waveshelf.lyrics")
LRCLIB = "https://lrclib.net/api"
RETRY_DAYS = 30
TIMESTAMP = re.compile(r"^\s*\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")

SCHEMA = """
CREATE TABLE IF NOT EXISTS lyrics (
    track_id INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
    synced TEXT,
    plain TEXT,
    instrumental INTEGER NOT NULL DEFAULT 0,
    source TEXT,           -- lrc-file | tags | lrclib | none
    fetched INTEGER NOT NULL
);
"""


def init(conn):
    conn.executescript(SCHEMA)


def is_synced(text: str | None) -> bool:
    if not text:
        return False
    lines = [line for line in text.splitlines() if line.strip()]
    return bool(lines) and sum(1 for line in lines if TIMESTAMP.match(line)) >= max(2, len(lines) // 2)


def _split(text: str | None) -> tuple[str | None, str | None]:
    """(synced, plain) from a lyrics text that may or may not carry [mm:ss] timestamps."""
    if not text or not text.strip():
        return None, None
    text = text.replace("\r\n", "\n").strip()
    if is_synced(text):
        plain = "\n".join(TIMESTAMP.sub("", line).strip() for line in text.splitlines()
                          if not re.match(r"^\s*\[[a-z]+:", line, re.I))  # drop [ar:...] style headers
        return text, plain.strip() or None
    return None, text


def _from_file(path: str) -> tuple[str | None, str | None, str] | None:
    stem = os.path.splitext(path)[0]
    for candidate in (stem + ".lrc", stem + ".LRC", stem + ".txt"):
        if os.path.isfile(candidate):
            try:
                with open(candidate, encoding="utf-8-sig", errors="replace") as fh:
                    synced, plain = _split(fh.read(200_000))
                if synced or plain:
                    return synced, plain, "lrc-file"
            except OSError:
                pass
    try:
        import mutagen
        f = mutagen.File(path)
    except Exception:
        return None
    tags = getattr(f, "tags", None)
    if not tags:
        return None
    text = None
    try:
        if hasattr(tags, "getall"):  # ID3
            frames = tags.getall("USLT")
            text = frames[0].text if frames else None
        else:
            for key in ("LYRICS", "lyrics", "UNSYNCEDLYRICS", "unsyncedlyrics", "\xa9lyr"):
                v = tags.get(key)
                if v:
                    text = v[0] if isinstance(v, list) else v
                    break
    except Exception:
        text = None
    synced, plain = _split(text if isinstance(text, str) else None)
    return (synced, plain, "tags") if (synced or plain) else None


def _lrclib(t: dict) -> dict | None:
    """Best LRCLIB record for a song, or None."""
    from .metadata import http_get, sim
    params = {"track_name": t["title"], "artist_name": t["artist"]}
    if t.get("album") and not t.get("album_from_folder"):
        params["album_name"] = t["album"]
    if t.get("duration"):
        params["duration"] = int(round(t["duration"]))
    rec = http_get(f"{LRCLIB}/get", params)
    if rec:
        return rec
    # No exact record: search, and accept only the same song (title + artist) with the same length.
    found = http_get(f"{LRCLIB}/search", {"track_name": t["title"], "artist_name": t["artist"]}) or []
    best = None
    for r in found:
        if sim(r.get("trackName"), t["title"]) < 0.9 or sim(r.get("artistName"), t["artist"]) < 0.85:
            continue
        if t.get("duration") and r.get("duration") and abs(r["duration"] - t["duration"]) > 3:
            continue
        if best is None or (r.get("syncedLyrics") and not best.get("syncedLyrics")):
            best = r
    return best


def get(track_id: int) -> dict:
    """{synced, plain, instrumental, source} for a song; status 'busy' when LRCLIB is resting."""
    from .metadata import Offline, SourceBusy, Throttled
    with db.session() as conn:
        t = conn.execute("""SELECT t.id, t.path, t.title, COALESCE(t.artist_credit, a.name) AS artist,
                                   a.name AS main_artist, al.title AS album, t.duration, t.album_from_folder
                            FROM tracks t JOIN artists a ON a.id=t.artist_id JOIN albums al ON al.id=t.album_id
                            WHERE t.id=?""", (track_id,)).fetchone()
        if not t:
            raise LookupError("Song not found")
        t = dict(t)
        row = conn.execute("SELECT * FROM lyrics WHERE track_id=?", (track_id,)).fetchone()
    if row and (row["source"] != "none" or time.time() - row["fetched"] < RETRY_DAYS * 86400):
        return _out(dict(row))
    found = _from_file(t["path"])
    rec = None
    if not found and config.LYRICS_ONLINE:
        try:
            rec = _lrclib(t)
            if rec is None and t["main_artist"] != t["artist"]:  # "Artist feat. X" -> try the main artist
                rec = _lrclib({**t, "artist": t["main_artist"]})
        except (SourceBusy, Throttled, Offline) as exc:
            return {"status": "busy", "message": str(exc)}
        except Exception as exc:
            log.info("Lyrics lookup failed for %s: %s", t["title"], exc)
            return {"status": "error", "message": "Couldn't look up lyrics right now"}
    if found:
        data = {"synced": found[0], "plain": found[1], "instrumental": 0, "source": found[2]}
    elif rec:
        data = {"synced": rec.get("syncedLyrics") or None, "plain": rec.get("plainLyrics") or None,
                "instrumental": 1 if rec.get("instrumental") else 0, "source": "lrclib"}
    else:
        data = {"synced": None, "plain": None, "instrumental": 0, "source": "none"}
    if data["source"] != "none" or config.LYRICS_ONLINE:
        with db.session() as conn:
            conn.execute("INSERT OR REPLACE INTO lyrics(track_id, synced, plain, instrumental, source, fetched) "
                         "VALUES(?,?,?,?,?,?)", (track_id, data["synced"], data["plain"], data["instrumental"],
                                                 data["source"], int(time.time())))
    return _out(data)


def _out(d: dict) -> dict:
    return {"status": "ok" if (d.get("synced") or d.get("plain") or d.get("instrumental")) else "none",
            "synced": d.get("synced"), "plain": d.get("plain"), "instrumental": bool(d.get("instrumental")),
            "source": d.get("source")}


def forget(conn, track_id: int):
    conn.execute("DELETE FROM lyrics WHERE track_id=?", (track_id,))
