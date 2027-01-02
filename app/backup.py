"""Automatic copies of the database (accounts, playlists, likes, play history, podcast progress), and
putting one back.

Uses SQLite's online backup both ways, so it's safe while Waveshelf is running. Copies go to
<data>/backups, or BACKUP_DIR.
"""
import glob
import logging
import os
import sqlite3
import threading
import time

from . import config, db

log = logging.getLogger("waveshelf.backup")
DIR = config.BACKUP_DIR
_lock = threading.Lock()


def make(label: str = "") -> dict:
    """Write a backup now; returns its info. Old backups beyond BACKUP_KEEP are removed."""
    with _lock:
        os.makedirs(DIR, exist_ok=True)
        stem = time.strftime("waveshelf-%Y%m%d-%H%M%S") + (f"-{label}" if label else "")
        name, n = stem + ".db", 1
        while os.path.exists(os.path.join(DIR, name)):  # two in one second (a restore right after a backup)
            n += 1
            name = f"{stem}-{n}.db"
        tmp = os.path.join(DIR, name + ".part")
        src = sqlite3.connect(config.DB_PATH)
        try:
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
                ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                dst.close()
        finally:
            src.close()
        if ok != "ok":
            os.remove(tmp)
            raise RuntimeError(f"Backup failed its integrity check: {ok}")
        os.replace(tmp, os.path.join(DIR, name))
        for old in listing()[config.BACKUP_KEEP:]:
            try:
                os.remove(os.path.join(DIR, old["name"]))
            except OSError:
                pass
        with db.session() as conn:
            db.set_meta(conn, "last_backup", int(time.time()))
        log.info("Database backed up to %s", name)
        return next(b for b in listing() if b["name"] == name)


def listing() -> list[dict]:
    """Backups, newest first."""
    out = []
    for path in glob.glob(os.path.join(DIR, "waveshelf-*.db")):
        st = os.stat(path)
        out.append({"name": os.path.basename(path), "size": st.st_size, "created": st.st_mtime})
    return sorted(out, key=lambda b: (b["created"], b["name"]), reverse=True)


def path_of(name: str) -> str | None:
    """Full path of a backup by name (refuses anything that isn't one of ours)."""
    if os.path.basename(name) != name or not name.startswith("waveshelf-") or not name.endswith(".db"):
        return None
    path = os.path.join(DIR, name)
    return path if os.path.isfile(path) else None


def due(conn) -> bool:
    if not config.BACKUP_DAYS:
        return False
    return time.time() - int(db.get_meta(conn, "last_backup", 0)) > config.BACKUP_DAYS * 86400


# ------------------------------------------------------------------ putting one back
class NotABackup(ValueError):
    """The file isn't a Waveshelf database (or is damaged)."""


def inspect(path: str) -> dict:
    """What a backup holds: {users, tracks, playlists}. Raises NotABackup if it isn't a usable one."""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise NotABackup(f"Can't open it: {exc}") from exc
    try:
        if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise NotABackup("The file is damaged")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"users", "tracks", "albums"} <= tables:
            raise NotABackup("That isn't a Waveshelf database")
        count = lambda t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] if t in tables else 0
        info = {"users": count("users"), "tracks": count("tracks"), "playlists": count("playlists")}
    except sqlite3.DatabaseError as exc:
        raise NotABackup("That isn't a Waveshelf database") from exc
    finally:
        conn.close()
    if not info["users"]:
        raise NotABackup("That backup has no accounts in it")
    return info


def restore(path: str) -> dict:
    """Replace the database with a backup (while running). A copy of the current database is saved first,
    unless it has no accounts (a fresh start). Returns what the restored database holds."""
    info = inspect(path)
    with db.session() as conn:
        current_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if current_users:
        make("before-restore")
    with _lock:
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        dst = sqlite3.connect(config.DB_PATH, timeout=60)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
    db.init()  # an older backup gets the tables and columns added since it was made
    log.warning("Database restored from %s (%d accounts, %d songs)", os.path.basename(path), info["users"], info["tracks"])
    return info


def upload_path() -> str:
    """Where an upload is written while it arrives (then adopt() checks and keeps it)."""
    os.makedirs(DIR, exist_ok=True)
    stem, n = time.strftime("waveshelf-%Y%m%d-%H%M%S-uploaded"), 1
    while os.path.exists(os.path.join(DIR, f"{stem}.db")) or os.path.exists(os.path.join(DIR, f"{stem}.db.part")):
        n += 1
        stem = time.strftime("waveshelf-%Y%m%d-%H%M%S-uploaded") + f"-{n}"
    return os.path.join(DIR, f"{stem}.db.part")


def adopt(part: str) -> str:
    """Check an uploaded file and keep it as a backup; returns its path. Removes it if it isn't one."""
    try:
        inspect(part)
    except NotABackup:
        os.remove(part)
        raise
    path = part.removesuffix(".part")
    os.replace(part, path)
    return path


MAX_UPLOAD = 4 * 1024 ** 3
