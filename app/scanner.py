"""Music library scanner: walks MUSIC_DIRS, reads tags with mutagen, caches cover art."""
import base64
import logging
import os
import threading
import time

import mutagen

from . import config, db

log = logging.getLogger("waveshelf.scanner")

AUDIO_EXT = {".mp3", ".flac", ".m4a", ".mp4", ".aac", ".ogg", ".oga", ".opus", ".wav",
             ".wma", ".aif", ".aiff", ".alac", ".ape", ".wv"}
COVER_NAMES = ["cover", "folder", "front", "album", "albumart", "artwork"]
COVER_EXT = [".jpg", ".jpeg", ".png", ".webp"]

status = {"running": False, "scanned": 0, "added": 0, "updated": 0, "removed": 0,
          "started": None, "finished": None, "error": None, "current": ""}
_lock = threading.Lock()


def _first(tags, *keys):
    for key in keys:
        try:
            v = tags.get(key)
        except Exception:
            v = None
        if isinstance(v, list):
            v = v[0] if v else None
        if v is not None and str(v).strip():
            return str(v).strip()
    return None


def _num(value):
    if not value:
        return None
    try:
        return int(str(value).split("/")[0].strip())
    except ValueError:
        return None


def _year(value):
    if not value:
        return None
    digits = "".join(ch for ch in str(value)[:4] if ch.isdigit())
    return int(digits) if len(digits) == 4 else None


def read_tags(path: str) -> dict:
    try:
        f = mutagen.File(path, easy=True)
    except Exception:
        f = None
    tags = (f.tags if f is not None and f.tags is not None else {}) or {}
    duration = 0.0
    try:
        duration = float(f.info.length) if f is not None and f.info else 0.0
    except Exception:
        pass
    base = os.path.splitext(os.path.basename(path))[0]
    folder = os.path.basename(os.path.dirname(path))
    artist = _first(tags, "artist", "performer", "Author") or "Unknown Artist"
    album = _first(tags, "album", "WM/AlbumTitle")
    return {
        "title": _first(tags, "title", "Title") or base,
        "artist": artist,
        "albumartist": _first(tags, "albumartist", "album artist", "album_artist", "WM/AlbumArtist"),
        "album": album or folder or "Unknown Album",
        "album_from_folder": not album,
        "track_no": _num(_first(tags, "tracknumber", "WM/TrackNumber")),
        "disc_no": _num(_first(tags, "discnumber", "WM/PartOfSet")),
        "year": _year(_first(tags, "date", "originaldate", "year", "WM/Year")),
        "genre": _first(tags, "genre", "WM/Genre"),
        "duration": duration,
        "format": os.path.splitext(path)[1].lower().lstrip("."),
    }


def extract_embedded_cover(path: str) -> bytes | None:
    try:
        f = mutagen.File(path)
    except Exception:
        return None
    if f is None:
        return None
    pics = getattr(f, "pictures", None)  # FLAC
    if pics:
        return pics[0].data
    tags = f.tags
    if tags is None:
        return None
    try:
        if hasattr(tags, "getall"):  # ID3
            apic = tags.getall("APIC")
            if apic:
                return apic[0].data
        if "covr" in tags:  # MP4
            return bytes(tags["covr"][0])
        block = tags.get("metadata_block_picture") or tags.get("METADATA_BLOCK_PICTURE")
        if block:  # Ogg / Opus
            from mutagen.flac import Picture
            return Picture(base64.b64decode(block[0])).data
        for key in list(tags.keys()):  # ASF (wma)
            if str(key).startswith("WM/Picture"):
                val = tags[key][0].value
                return val[val.find(b"\xff\xd8"):] if b"\xff\xd8" in val else None
    except Exception:
        return None
    return None


def find_folder_cover(directory: str) -> str | None:
    try:
        names = os.listdir(directory)
    except OSError:
        return None
    lower = {n.lower(): n for n in names}
    for stem in COVER_NAMES:
        for ext in COVER_EXT:
            if stem + ext in lower:
                return os.path.join(directory, lower[stem + ext])
    for n in names:  # any image in the folder
        if os.path.splitext(n)[1].lower() in COVER_EXT:
            return os.path.join(directory, n)
    return None


def _save_cover(album_id: int, data: bytes) -> str:
    ext = ".png" if data[:4] == b"\x89PNG" else ".webp" if data[8:12] == b"WEBP" else ".jpg"
    path = os.path.join(config.COVER_DIR, f"album_{album_id}{ext}")
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def _artist_id(conn, name: str, cache: dict) -> int:
    if name in cache:
        return cache[name]
    row = conn.execute("SELECT id FROM artists WHERE name=?", (name,)).fetchone()
    aid = row["id"] if row else conn.execute("INSERT INTO artists(name) VALUES(?)", (name,)).lastrowid
    cache[name] = aid
    return aid


def _album_id(conn, title: str, artist_id: int, year, cache: dict) -> int:
    key = (title, artist_id)
    if key in cache:
        return cache[key]
    row = conn.execute("SELECT id, year FROM albums WHERE title=? AND artist_id=?", key).fetchone()
    if row:
        aid = row["id"]
        if year and not row["year"]:
            conn.execute("UPDATE albums SET year=? WHERE id=?", (year, aid))
    else:
        aid = conn.execute("INSERT INTO albums(title,artist_id,year,added_at) VALUES(?,?,?,?)",
                           (title, artist_id, year, int(time.time()))).lastrowid
    cache[key] = aid
    return aid


def _process_dir(conn, directory, files, existing, caches, full):
    """Read every audio file in one folder (if any changed) so compilations group correctly."""
    stats = {}
    changed = False
    for name in files:
        path = os.path.join(directory, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        stats[path] = st
        ex = existing.get(path)
        if full or not ex or ex["mtime"] != int(st.st_mtime) or ex["size"] != st.st_size:
            changed = True
    if not changed:
        return list(stats.keys())

    metas = {p: read_tags(p) for p in stats}
    # Untagged compilations: same album title in one folder with several artists -> "Various Artists".
    by_album: dict[str, set] = {}
    for m in metas.values():
        if not m["albumartist"] and not m["album_from_folder"]:
            by_album.setdefault(m["album"], set()).add(m["artist"])

    folder_cover = None
    folder_cover_checked = False
    now = int(time.time())
    for path, m in metas.items():
        status["current"] = path
        status["scanned"] += 1
        album_artist = m["albumartist"] or (
            "Various Artists" if not m["album_from_folder"] and len(by_album.get(m["album"], ())) > 1
            else m["artist"])
        artist_id = _artist_id(conn, m["artist"], caches["artist"])
        album_artist_id = _artist_id(conn, album_artist, caches["artist"])
        album_id = _album_id(conn, m["album"], album_artist_id, m["year"], caches["album"])
        st = stats[path]
        values = (m["title"], artist_id, album_id, m["track_no"], m["disc_no"], m["duration"],
                  m["genre"], m["year"], m["format"], st.st_size, int(st.st_mtime))
        if path in existing:
            conn.execute("UPDATE tracks SET title=?,artist_id=?,album_id=?,track_no=?,disc_no=?,duration=?,"
                         "genre=?,year=?,format=?,size=?,mtime=? WHERE id=?", values + (existing[path]["id"],))
            status["updated"] += 1
        else:
            conn.execute("INSERT INTO tracks(title,artist_id,album_id,track_no,disc_no,duration,genre,year,"
                         "format,size,mtime,path,added_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         values + (path, now))
            status["added"] += 1

        if album_id not in caches["covered"]:
            row = conn.execute("SELECT cover_path FROM albums WHERE id=?", (album_id,)).fetchone()
            if row["cover_path"] and os.path.exists(row["cover_path"]) and not full:
                caches["covered"].add(album_id)
            else:
                if not folder_cover_checked:
                    folder_cover = find_folder_cover(directory)
                    folder_cover_checked = True
                data = extract_embedded_cover(path)
                if data is None and folder_cover:
                    try:
                        with open(folder_cover, "rb") as fh:
                            data = fh.read()
                    except OSError:
                        data = None
                if data:
                    conn.execute("UPDATE albums SET cover_path=? WHERE id=?", (_save_cover(album_id, data), album_id))
                    caches["covered"].add(album_id)
    return list(stats.keys())


def scan(full: bool = False) -> None:
    if not _lock.acquire(blocking=False):
        return
    try:
        status.update(running=True, scanned=0, added=0, updated=0, removed=0, error=None,
                      started=int(time.time()), finished=None, current="")
        conn = db.connect()
        try:
            existing = {r["path"]: dict(r) for r in conn.execute("SELECT id, path, mtime, size FROM tracks")}
            caches = {"artist": {}, "album": {}, "covered": set()}
            seen = set()
            available_roots = []
            for root in config.MUSIC_DIRS:
                root = os.path.abspath(root)
                if not os.path.isdir(root) or not os.listdir(root):
                    log.warning("Music folder missing or empty, skipping (and keeping its tracks): %s", root)
                    continue
                available_roots.append(root)
                for directory, dirs, files in os.walk(root, followlinks=True):
                    dirs[:] = [d for d in dirs if not d.startswith(".")]
                    audio = sorted(f for f in files if not f.startswith(".")
                                   and os.path.splitext(f)[1].lower() in AUDIO_EXT)
                    if audio:
                        seen.update(_process_dir(conn, directory, audio, existing, caches, full))
                        conn.commit()

            # Remove tracks whose files are gone (only under folders that are currently reachable).
            gone = [t for p, t in existing.items() if p not in seen
                    and any(p.startswith(r + os.sep) for r in available_roots)]
            for t in gone:
                conn.execute("DELETE FROM tracks WHERE id=?", (t["id"],))
            status["removed"] = len(gone)
            for row in conn.execute("SELECT id, cover_path FROM albums WHERE id NOT IN "
                                    "(SELECT DISTINCT album_id FROM tracks)").fetchall():
                if row["cover_path"] and os.path.exists(row["cover_path"]):
                    try:
                        os.remove(row["cover_path"])
                    except OSError:
                        pass
                conn.execute("DELETE FROM albums WHERE id=?", (row["id"],))
            conn.execute("DELETE FROM artists WHERE id NOT IN (SELECT artist_id FROM tracks) "
                         "AND id NOT IN (SELECT artist_id FROM albums)")
            db.set_meta(conn, "last_scan", int(time.time()))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # keep the server alive
        log.exception("Scan failed")
        status["error"] = str(exc)
    finally:
        status.update(running=False, finished=int(time.time()), current="")
        _lock.release()
