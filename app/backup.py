"""Automatic copies of the database (accounts, playlists, likes, play history, podcast progress).

Uses SQLite's online backup, so it's safe while Waveshelf is running. Copies go to <data>/backups.
"""
import glob
import logging
import os
import sqlite3
import threading
import time

from . import config, db

log = logging.getLogger("waveshelf.backup")
DIR = os.path.join(config.DATA_DIR, "backups")
_lock = threading.Lock()


def make() -> dict:
    """Write a backup now; returns its info. Old backups beyond BACKUP_KEEP are removed."""
    with _lock:
        os.makedirs(DIR, exist_ok=True)
        name = time.strftime("waveshelf-%Y%m%d-%H%M%S.db")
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
        out.append({"name": os.path.basename(path), "size": st.st_size, "created": int(st.st_mtime)})
    return sorted(out, key=lambda b: b["name"], reverse=True)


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
