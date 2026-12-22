"""Music library scanner: walks MUSIC_DIRS, reads tags with mutagen, caches cover art."""
import base64
import logging
import os
import threading
import time

import mutagen

from . import artists, cleanup, config, db, dedupe, edits, filenames, loudness

log = logging.getLogger("waveshelf.scanner")

AUDIO_EXT = {".mp3", ".flac", ".m4a", ".mp4", ".aac", ".ogg", ".oga", ".opus", ".wav",
             ".wma", ".aif", ".aiff", ".alac", ".ape", ".wv"}
COVER_NAMES = ["cover", "folder", "front", "album", "albumart", "artwork"]
COVER_EXT = [".jpg", ".jpeg", ".png", ".webp"]

status = {"running": False, "scanned": 0, "added": 0, "updated": 0, "removed": 0, "duplicates": 0,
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


def read_tags(path: str, root: str | None = None, numbered: bool = False, known_artist=None) -> dict:
    """Tags from the file; anything missing (or useless, like "Track 01") is worked out from the file name
    and folders. `known_artist(name)` says whether an artist is already in the library (helps pick
    "Title - Artist" vs "Artist - Title")."""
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
    tag_title = _first(tags, "title", "Title")
    tag_artist = _first(tags, "artist", "performer", "Author")
    tag_album = _first(tags, "album", "WM/AlbumTitle")
    track_no = _num(_first(tags, "tracknumber", "WM/TrackNumber"))
    disc_no = _num(_first(tags, "discnumber", "WM/PartOfSet"))
    year = _year(_first(tags, "date", "originaldate", "year", "WM/Year"))

    title, artist, album = tag_title, tag_artist, tag_album
    if filenames.is_junk_title(tag_title, base) or not tag_artist or not tag_album or not track_no:
        readings = filenames.parse_path(path, root, numbered, tag_artist)
        if known_artist and not tag_artist:
            # Prefer the reading whose artist is already in the library ("Bohemian Rhapsody - Queen")
            readings.sort(key=lambda r: 0 if r["artist"] and known_artist(r["artist"]) else 1)
        if readings:
            r = readings[0]
            if filenames.is_junk_title(tag_title, base):
                title = r["title"]
            if r["how"] != "title, folder guess":  # a lone folder name isn't shown as the artist
                artist = artist or r["artist"]
            album = album or r["album"]
            # Track and disc numbers only come from the file's tags, never from its name.
            year = year or r["year"]
    artist = artist or "Unknown Artist"
    title = title or base
    # Video-site titles ("Artist ft X - Song (Official Video)") -> clean title + credit, for display.
    clean, credit = cleanup.clean_title(title, None if artist == "Unknown Artist" else artist)
    return {
        "title": tag_title or base,          # raw title tag (or the file name) for change detection
        "display_title": clean,
        "credit": credit,
        "title_from_file": not tag_title,
        "mb_album_id": _first(tags, "musicbrainz_albumid", "MusicBrainz/Album Id"),
        "mb_track_id": _first(tags, "musicbrainz_trackid", "MusicBrainz/Track Id"),
        "artist": artist,
        "albumartist": _first(tags, "albumartist", "album artist", "album_artist", "WM/AlbumArtist"),
        "album": album or folder or "Unknown Album",
        # No real album name (missing, or a placeholder like "music" / "Downloads")
        "album_from_folder": not tag_album or cleanup.is_generic_album(tag_album),
        "track_no": track_no,
        "disc_no": disc_no,
        "year": year,
        "genre": cleanup.clean_genre(_first(tags, "genre", "WM/Genre")),
        "duration": duration,
        "format": os.path.splitext(path)[1].lower().lstrip("."),
        "lufs": loudness.from_tags(path, tags),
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
    """Raw tag artist name -> artist row (follows merges made by the online lookup)."""
    if name in cache:
        return cache[name]
    row = conn.execute("SELECT artist_id FROM artist_keys k JOIN artists a ON a.id=k.artist_id WHERE k.name=?",
                       (name,)).fetchone()
    if row:
        aid = row["artist_id"]
    else:
        row = conn.execute("SELECT id FROM artists WHERE name=?", (name,)).fetchone()
        aid = row["id"] if row else conn.execute("INSERT INTO artists(name, sort_name) VALUES(?,?)",
                                                 (name, db.sort_key_text(name))).lastrowid
        conn.execute("INSERT OR REPLACE INTO artist_keys(name, artist_id) VALUES(?,?)", (name, aid))
    cache[name] = aid
    return aid


def _album_id(conn, title: str, album_artist: str, artist_id: int, year, cache: dict) -> int:
    """Raw (album title, album artist) -> album row (follows merges made by the online lookup)."""
    key = f"{title}\x1f{album_artist}"
    if key in cache:
        return cache[key]
    row = conn.execute("SELECT a.id, a.year FROM album_keys k JOIN albums a ON a.id=k.album_id WHERE k.key=?",
                       (key,)).fetchone()
    if row:
        aid = row["id"]
        if year and not row["year"]:
            conn.execute("UPDATE albums SET year=? WHERE id=?", (year, aid))
    else:
        aid = conn.execute("INSERT INTO albums(title, sort_title, artist_id, year, added_at) VALUES(?,?,?,?,?)",
                           (title, db.sort_key_text(title), artist_id, year, int(time.time()))).lastrowid
        conn.execute("INSERT OR REPLACE INTO album_keys(key, album_id) VALUES(?,?)", (key, aid))
    cache[key] = aid
    return aid


TAG_FIELDS = ("title", "artist", "album", "albumartist")


def _process_dir(conn, directory, files, existing, caches, full, root=None):
    """Read every audio file in one folder (if any changed) so compilations group correctly."""
    stats = {}
    changed = False
    seen = []
    for name in files:
        path = os.path.join(directory, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        seen.append(path)
        dup = caches["dups"].get(path)
        if dup:
            if dup == (st.st_size, int(st.st_mtime)):
                continue  # a hidden duplicate that hasn't changed: skip it
            dedupe.forget(conn, path)  # it changed: read it again (and check again after the scan)
        stats[path] = st
        ex = existing.get(path)
        if full or not ex or ex["mtime"] != int(st.st_mtime) or ex["size"] != st.st_size:
            changed = True
    if not changed:
        return seen

    numbered = filenames.numbered_folder(list(files))

    def known_artist(name):
        return name in caches["artist"] or conn.execute(
            "SELECT 1 FROM artists WHERE name=? COLLATE NOCASE LIMIT 1", (name,)).fetchone() is not None

    metas = {p: read_tags(p, root, numbered, known_artist) for p in stats}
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
        m["credit"] = artists.credit_for(conn, artist_id, m["artist"], m["credit"])  # 'X & Y' merged into X
        album_artist_id = _artist_id(conn, album_artist, caches["artist"])
        album_id = _album_id(conn, m["album"], album_artist, album_artist_id, m["year"], caches["album"])
        st = stats[path]
        raw = (m["title"], m["artist"], m["album"], m["albumartist"], m["track_no"], m["disc_no"], m["year"],
               m["genre"], m["mb_album_id"], m["mb_track_id"], int(m["album_from_folder"]))
        tech = (m["duration"], m["format"], st.st_size, int(st.st_mtime))
        display = (m["display_title"], artist_id, album_id, m["track_no"], m["disc_no"], m["genre"], m["year"])
        ex = existing.get(path)
        if ex:
            old = conn.execute("SELECT tag_title, tag_artist, tag_album, tag_albumartist, mb_recording_id, album_id "
                               "FROM tracks WHERE id=?", (ex["id"],)).fetchone()
            retagged = old["tag_title"] is not None and (
                (old["tag_title"], old["tag_artist"], old["tag_album"], old["tag_albumartist"])
                != (m["title"], m["artist"], m["album"], m["albumartist"]))
            conn.execute("UPDATE tracks SET tag_title=?,tag_artist=?,tag_album=?,tag_albumartist=?,tag_track_no=?,"
                         "tag_disc_no=?,tag_year=?,tag_genre=?,tag_mb_album_id=?,tag_mb_track_id=?,album_from_folder=?,"
                         "duration=?,format=?,size=?,mtime=? WHERE id=?", raw + tech + (ex["id"],))
            if old["mb_recording_id"] and not retagged:
                pass  # matched online: keep the looked-up title/artist/album/numbers
            else:
                conn.execute("UPDATE tracks SET title=?,artist_id=?,album_id=?,track_no=?,disc_no=?,genre=?,year=?,"
                             "artist_credit=?,mb_recording_id=NULL,"
                             "mb_status=CASE WHEN ? THEN NULL ELSE mb_status END WHERE id=?",
                             display + (m["credit"], int(retagged or not old["mb_recording_id"] and old["album_id"] != album_id),
                                        ex["id"]))
                if retagged or old["album_id"] != album_id:
                    conn.execute("UPDATE albums SET mb_status=NULL WHERE id=? AND COALESCE(mb_status,'') "
                                 "NOT IN ('ignored','manual')", (album_id,))
            conn.execute("DELETE FROM lyrics WHERE track_id=?", (ex["id"],))  # may have new lyrics tags
            # the file changed: take loudness from its tags again, or measure it again
            conn.execute("UPDATE tracks SET lufs=?, loud_status=? WHERE id=?",
                         (m["lufs"], "tag" if m["lufs"] is not None else None, ex["id"]))
            status["updated"] += 1
        else:
            conn.execute("INSERT INTO tracks(title,artist_id,album_id,track_no,disc_no,genre,year,artist_credit,"
                         "tag_title,tag_artist,tag_album,tag_albumartist,tag_track_no,tag_disc_no,tag_year,tag_genre,"
                         "tag_mb_album_id,tag_mb_track_id,album_from_folder,duration,format,size,mtime,path,added_at) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         display + (m["credit"],) + raw + tech + (path, now))
            if m["lufs"] is not None:
                conn.execute("UPDATE tracks SET lufs=?, loud_status='tag' WHERE path=?", (m["lufs"], path))
            # New file in an album that was already looked up -> look it up again (fills in the new track).
            conn.execute("UPDATE albums SET mb_status=NULL WHERE id=? AND mb_status='matched'", (album_id,))
            status["added"] += 1

        if album_id not in caches["covered"]:
            row = conn.execute("SELECT cover_path, cover_source FROM albums WHERE id=?", (album_id,)).fetchone()
            has_cover = row["cover_path"] and os.path.exists(row["cover_path"])
            if has_cover and not full:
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
                    conn.execute("UPDATE albums SET cover_path=?, cover_source='file' WHERE id=?",
                                 (_save_cover(album_id, data), album_id))
                    caches["covered"].add(album_id)
    return seen


TIDY_EVERY = 6 * 3600


def scan(full: bool = False) -> None:
    if not _lock.acquire(blocking=False):
        return
    released = 0
    try:
        status.update(running=True, scanned=0, added=0, updated=0, removed=0, duplicates=0, error=None, changed=False,
                      started=int(time.time()), finished=None, current="")
        conn = db.connect()
        try:
            if db.get_meta(conn, "needs_full_scan") == "1":
                full = True
            if not config.HIDE_DUPLICATES and dedupe.restore_all(conn):
                full = True  # duplicates were hidden before: read them back in
            existing = {r["path"]: dict(r) for r in conn.execute("SELECT id, path, mtime, size FROM tracks")}
            caches = {"artist": {}, "album": {}, "covered": set(), "dups": dedupe.skipped(conn)}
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
                        seen.update(_process_dir(conn, directory, audio, existing, caches, full, root))
                        conn.commit()

            # Remove tracks whose files are gone (only under folders that are currently reachable).
            gone = [t for p, t in existing.items() if p not in seen
                    and any(p.startswith(r + os.sep) for r in available_roots)]
            status["removed"] = len(gone)
            # When no file changed, the tidy-up below has nothing new to do: skip it (it still runs
            # every few hours to catch duplicates found later by the online lookups).
            changed = bool(full or status["added"] or status["updated"] or gone)
            status["changed"] = changed
            last_tidy = int(db.get_meta(conn, "scan_tidied") or 0)
            if not changed and time.time() - last_tidy < TIDY_EVERY:
                status["duplicates"] = conn.execute("SELECT COUNT(*) FROM duplicate_files").fetchone()[0]
                db.set_meta(conn, "last_scan", int(time.time()))
                conn.commit()
                return
            edits.reapply(conn)  # hand-edited details win over the file's tags
            for t in gone:
                conn.execute("DELETE FROM tracks WHERE id=?", (t["id"],))
            artists.consolidate(conn)  # one entry per artist: merge spellings and collaborations
            # Hidden copies whose kept copy just disappeared come back on a follow-up scan.
            released = dedupe.release_orphans(conn)
            status["duplicates"] = dedupe.run(conn)
            conn.commit()
            for row in conn.execute("SELECT id, cover_path FROM albums WHERE id NOT IN "
                                    "(SELECT DISTINCT album_id FROM tracks)").fetchall():
                # Only Waveshelf's own copies: a cover.jpg in a music folder is the user's file.
                if row["cover_path"] and row["cover_path"].startswith(config.COVER_DIR + os.sep) and os.path.exists(row["cover_path"]):
                    try:
                        os.remove(row["cover_path"])
                    except OSError:
                        pass
                conn.execute("DELETE FROM albums WHERE id=?", (row["id"],))
            conn.execute("DELETE FROM artists WHERE id NOT IN (SELECT artist_id FROM tracks) "
                         "AND id NOT IN (SELECT artist_id FROM albums)")
            conn.execute("DELETE FROM album_keys WHERE album_id NOT IN (SELECT id FROM albums)")
            conn.execute("DELETE FROM artist_keys WHERE artist_id NOT IN (SELECT id FROM artists)")
            db.set_meta(conn, "last_scan", int(time.time()))
            db.set_meta(conn, "scan_tidied", int(time.time()))
            db.set_meta(conn, "needs_full_scan", "0")
            conn.execute("DELETE FROM file_hashes WHERE path NOT IN (SELECT path FROM tracks) "
                         "AND path NOT IN (SELECT path FROM duplicate_files)")
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # keep the server alive
        log.exception("Scan failed")
        status["error"] = str(exc)
    finally:
        status.update(running=False, finished=int(time.time()), current="")
        _lock.release()
        if released:
            threading.Thread(target=scan, daemon=True).start()
        for hook in after_scan:
            try:
                hook()
            except Exception:
                log.exception("After-scan hook failed")


def rescan_file(path: str) -> None:
    """Read one file's tags again right now (used when a hand edit is undone)."""
    root = next((os.path.abspath(r) for r in config.MUSIC_DIRS
                 if os.path.abspath(path).startswith(os.path.abspath(r) + os.sep)), None)
    if not _lock.acquire(timeout=120):
        return
    try:
        conn = db.connect()
        try:
            existing = {r["path"]: dict(r) for r in conn.execute("SELECT id, path, mtime, size FROM tracks WHERE path=?", (path,))}
            caches = {"artist": {}, "album": {}, "covered": set(), "dups": {}}
            _process_dir(conn, os.path.dirname(path), [os.path.basename(path)], existing, caches, True, root)
            edits.reapply(conn)
            edits._tidy(conn)
            conn.commit()
        finally:
            conn.close()
    finally:
        _lock.release()


after_scan: list = []  # callables run when a scan finishes (e.g. start the online lookup)
