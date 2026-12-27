"""Volume leveling: how loud each song is, so loud ones can be turned down to match the rest.

Loudness comes from the file's ReplayGain or R128 tags when it has them, and otherwise is measured in the
background with ffmpeg's EBU R128 meter: one song at a time, at the lowest CPU priority, pausing while
the library is being scanned. Players then turn songs down toward TARGET_LUFS (they never boost, so
nothing clips). Files are never changed.
"""
import logging
import os
import re
import shutil
import subprocess
import threading
import time

from . import config, db

log = logging.getLogger("waveshelf.loudness")
FFMPEG = shutil.which("ffmpeg")
NICE = shutil.which("nice")
TARGET_LUFS = -16.0
status = {"running": False, "measured": 0, "current": ""}
_lock = threading.Lock()
_I = re.compile(r"I:\s+(-?\d+(?:\.\d+)?)\s+LUFS")
_DB = re.compile(r"(-?\+?\d+(?:\.\d+)?)\s*(?:dB)?", re.I)


def parse_gain(text) -> float | None:
    """'-6.32 dB' -> -6.32"""
    if text is None:
        return None
    if isinstance(text, bytes):
        text = text.decode("utf-8", "ignore")
    m = _DB.search(str(text))
    try:
        return float(m.group(1)) if m else None
    except ValueError:
        return None


def from_tags(path: str, easy_tags) -> float | None:
    """Loudness (LUFS) from ReplayGain (reference -18 LUFS) or Opus R128 (reference -23 LUFS) tags."""
    def first(*keys):
        for k in keys:
            try:
                v = easy_tags.get(k)
            except Exception:
                v = None
            if isinstance(v, list):
                v = v[0] if v else None
            if v:
                return v
        return None
    gain = parse_gain(first("replaygain_track_gain", "REPLAYGAIN_TRACK_GAIN"))
    if gain is None and path.lower().endswith((".m4a", ".mp4", ".aac", ".alac")):
        try:
            import mutagen
            raw = mutagen.File(path)
            v = raw.tags.get("----:com.apple.iTunes:replaygain_track_gain") if raw and raw.tags else None
            gain = parse_gain(v[0] if isinstance(v, list) and v else v)
        except Exception:
            gain = None
    if gain is not None and -30 < gain < 30:
        return round(-18.0 - gain, 2)
    r128 = first("r128_track_gain", "R128_TRACK_GAIN")
    try:
        if r128 is not None:
            return round(-23.0 - int(str(r128)) / 256.0, 2)
    except ValueError:
        pass
    return None


def measure(path: str) -> float | None:
    """Integrated loudness of (up to the first 15 minutes of) a file, or None."""
    if not FFMPEG:
        return None
    cmd = [FFMPEG, "-nostdin", "-hide_banner", "-nostats", "-t", "900", "-i", path, "-map", "a:0",
           "-af", "ebur128=framelog=quiet", "-f", "null", "-"]
    if NICE:
        cmd = [NICE, "-n", "19"] + cmd
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False).stderr
    except (subprocess.TimeoutExpired, OSError) as exc:
        log.info("Loudness measurement failed for %s: %s", path, exc)
        return None
    found = _I.findall(out)
    if not found:
        return None
    value = float(found[-1])
    return value if -70 < value < 5 else None


def pending(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM tracks WHERE lufs IS NULL AND loud_status IS NULL").fetchone()[0]


def run():
    """Measure every song that has no loudness yet (background, one at a time)."""
    from . import scanner
    if not (config.LEVEL_VOLUME and FFMPEG) or not _lock.acquire(blocking=False):
        return
    status.update(running=True, measured=0)
    try:
        while True:
            if scanner.status.get("running"):
                time.sleep(10)
                continue
            with db.session() as conn:
                row = conn.execute("SELECT id, path FROM tracks WHERE lufs IS NULL AND loud_status IS NULL "
                                   "ORDER BY added_at DESC LIMIT 1").fetchone()
            if not row:
                break
            status["current"] = os.path.basename(row["path"])
            lufs = measure(row["path"]) if os.path.exists(row["path"]) else None
            with db.session() as conn:
                conn.execute("UPDATE tracks SET lufs=?, loud_status=? WHERE id=?",
                             (lufs, "measured" if lufs is not None else "failed", row["id"]))
            status["measured"] += 1
    finally:
        status.update(running=False, current="")
        _lock.release()
        if status["measured"]:
            log.info("Measured the loudness of %d songs", status["measured"])


def start():
    threading.Thread(target=run, daemon=True).start()
