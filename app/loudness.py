"""Volume leveling (how loud each song is, so loud ones can be turned down to match the rest) and silence
trimming (how much silence each song starts and ends with, so players can skip it).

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


# ------------------------------------------------------------------ silence at the ends
SILENCE_DB = -50        # quieter than this counts as silence
HEAD_SECONDS = 30       # look this far into the start
TAIL_SECONDS = 45       # and this far back from the end
MIN_LEAD, MIN_TAIL = 0.4, 0.6   # shorter silences aren't worth skipping
_S_START = re.compile(r"silence_start:\s*(-?\d+(?:\.\d+)?)")
_S_END = re.compile(r"silence_end:\s*(-?\d+(?:\.\d+)?)")


def _silences(args: list[str]) -> list[tuple[float, float | None]]:
    """Silent stretches ffmpeg finds in part of a file: [(start, end or None if it runs to the end)]."""
    cmd = [FFMPEG, "-nostdin", "-hide_banner", "-nostats", *args, "-map", "a:0",
           "-af", f"silencedetect=noise={SILENCE_DB}dB:d=0.25", "-f", "null", "-"]
    if NICE:
        cmd = [NICE, "-n", "19"] + cmd
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False).stderr
    found = []
    for line in out.splitlines():
        if m := _S_START.search(line):
            found.append([max(0.0, float(m.group(1))), None])
        elif (m := _S_END.search(line)) and found and found[-1][1] is None:
            found[-1][1] = float(m.group(1))
    return [(a, b) for a, b in found]


def silence_edges(path: str, duration: float | None) -> tuple[float, float] | None:
    """(seconds of silence at the start, seconds at the end), with a little left in so nothing gets
    clipped; None if it couldn't be measured. A song that's silent for the whole first 30 seconds or most
    of its last 45 (hidden tracks, tests) is left alone."""
    if not FFMPEG or not duration or duration < 5:
        return None
    try:
        head = _silences(["-t", str(HEAD_SECONDS), "-i", path])
        tail_len = min(TAIL_SECONDS, duration)
        tail = _silences(["-sseof", f"-{tail_len:.3f}", "-i", path])
    except (subprocess.TimeoutExpired, OSError) as exc:
        log.info("Silence check failed for %s: %s", path, exc)
        return None
    lead = 0.0
    if head and head[0][0] <= 0.05 and head[0][1] is not None and head[0][1] < HEAD_SECONDS - 1:
        lead = head[0][1] - 0.05
    trail = 0.0
    if tail:
        start, end = tail[-1]
        if end is None or end >= tail_len - 0.05:
            trail = tail_len - start - 0.15
    lead = round(lead, 2) if lead >= MIN_LEAD else 0.0
    trail = round(trail, 2) if trail >= MIN_TAIL and trail < tail_len - 1 else 0.0
    if lead + trail > duration * 0.5:
        return 0.0, 0.0
    return lead, trail


def pending(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM tracks WHERE lufs IS NULL AND loud_status IS NULL").fetchone()[0]


def run():
    """Measure every song that has no loudness or silence check yet (background, one at a time)."""
    from . import scanner
    if not FFMPEG or not _lock.acquire(blocking=False):
        return
    status.update(running=True, measured=0)
    want_loud = "(lufs IS NULL AND loud_status IS NULL)" if config.LEVEL_VOLUME else "0"
    want_trim = "lead_trim IS NULL" if config.TRIM_SILENCE else "0"
    try:
        while True:
            if scanner.status.get("running"):
                time.sleep(10)
                continue
            with db.session() as conn:
                row = conn.execute(f"SELECT id, path, duration, {want_loud} AS loud, {want_trim} AS trim FROM tracks "
                                   f"WHERE {want_loud} OR {want_trim} ORDER BY added_at DESC LIMIT 1").fetchone()
            if not row:
                break
            status["current"] = os.path.basename(row["path"])
            here = os.path.exists(row["path"])
            with db.session() as conn:
                if row["loud"]:
                    lufs = measure(row["path"]) if here else None
                    conn.execute("UPDATE tracks SET lufs=?, loud_status=? WHERE id=?",
                                 (lufs, "measured" if lufs is not None else "failed", row["id"]))
                if row["trim"]:
                    edges = (silence_edges(row["path"], row["duration"]) if here else None) or (0.0, 0.0)
                    conn.execute("UPDATE tracks SET lead_trim=?, tail_trim=? WHERE id=?", (*edges, row["id"]))
            status["measured"] += 1
    finally:
        status.update(running=False, current="")
        _lock.release()
        if status["measured"]:
            log.info("Measured the loudness and silent ends of %d songs", status["measured"])


def start():
    threading.Thread(target=run, daemon=True).start()
