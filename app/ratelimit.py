"""One polite pace for every online source Waveshelf talks to.

Every request to an outside service goes through acquire(host) first. For each service there is
  * a minimum gap between requests, with a little random variation so requests don't tick like a clock;
  * an hourly cap, so a big first lookup is spread out instead of hammering a service for hours;
  * a rest period after the service says "slow down" (HTTP 429/503, or 403 from Apple/YouTube), doubling
    each time it happens again, and reset once requests go through fine.

When a fallback source is resting or at its hourly cap, the caller gets `Busy` straight away and moves on
to the next source instead of waiting; the item is looked up again on a later run.
"""
import random
import threading
import time
from collections import deque

from . import config

# host (or its parent domain): (seconds between requests, requests per hour, name shown in Settings)
LIMITS = {
    "musicbrainz.org": (1.2, 2400, "MusicBrainz"),          # asks for at most 1 request/second
    "coverartarchive.org": (0.5, 3000, "Cover Art Archive"),
    "api.deezer.com": (0.25, 2500, "Deezer"),                # allows 50 per 5 seconds; we use far less
    "itunes.apple.com": (3.0, 900, "Apple Music"),           # about 20 per minute before Apple says no
    "music.youtube.com": (2.0, 500, "YouTube Music"),        # unofficial: be gentle
    "www.youtube.com": (1.0, 600, "YouTube"),
    "wikidata.org": (0.5, 3000, "Wikidata"),
    "wikipedia.org": (0.5, 3000, "Wikipedia"),
    "wikimedia.org": (0.5, 3000, "Wikimedia"),
    "api.acoustid.org": (0.34, 1500, "AcoustID"),            # allows 3 per second
    "api.podcastindex.org": (0.5, 1500, "Podcast Index"),
    "lrclib.net": (1.0, 900, "LRCLIB lyrics"),
    "api.listenbrainz.org": (0.5, 1500, "ListenBrainz"),     # its limit is ~30 per 10 s per token
    "api.github.com": (5.0, 40, "GitHub"),                   # 60 an hour without an account; only the app link uses it
}
DEFAULT = (1.0, 1800, None)  # anything else (podcast feed hosts, chapter files): one a second at most
DOWNLOAD = (5.0, 60)  # podcast episode downloads, per host: one every 5 s at most, 60 an hour
PACES = {"gentle": (2.0, 0.5), "normal": (1.0, 1.0), "fast": (0.6, 1.5)}  # gap x, hourly cap x
SLOW_DOWN = {429, 503}
SLOW_DOWN_FORBIDDEN = ("itunes.apple.com", "youtube.com", "api.github.com")  # these answer 403 when they want you to back off


class Busy(Exception):
    """This source is resting or at its hourly cap; try another source or come back later."""

    def __init__(self, host: str, wait: float, why: str):
        super().__init__(f"{name_of(host)} is {why} (about {fmt_wait(wait)})")
        self.host, self.wait, self.why = host, wait, why


_lock = threading.Lock()
_state: dict[str, dict] = {}


def _key(host: str) -> str:
    host = (host or "").lower()
    if host.startswith("download:"):
        return host
    for k in LIMITS:
        if host == k or host.endswith("." + k):
            return k
    return host


def name_of(host: str) -> str:
    k = _key(host)
    if k.startswith("download:"):
        return f"Episode downloads ({k[9:]})"
    return LIMITS.get(k, DEFAULT)[2] or k


def fmt_wait(seconds: float) -> str:
    return f"{int(seconds)} s" if seconds < 90 else f"{round(seconds / 60)} min"


def _rule(k: str) -> tuple[float, int]:
    gap, per_hour = DOWNLOAD if k.startswith("download:") else LIMITS.get(k, DEFAULT)[:2]
    gx, hx = PACES.get(config.LOOKUP_PACE, PACES["normal"])
    return gap * gx, max(30, int(per_hour * hx))


def _st(k: str) -> dict:
    return _state.setdefault(k, {"next": 0.0, "recent": deque(), "rest_until": 0.0, "strikes": 0,
                                 "total": 0, "slowdowns": 0, "last_problem": None})


def acquire(host: str, max_wait: float | None = None) -> None:
    """Wait for this host's next free slot. With max_wait, raise Busy instead of waiting longer than that."""
    k = _key(host)
    gap, per_hour = _rule(k)
    with _lock:
        s = _st(k)
        now = time.monotonic()
        while s["recent"] and now - s["recent"][0] > 3600:
            s["recent"].popleft()
        start, why = max(now, s["next"]), "busy"
        if s["rest_until"] > start:
            start, why = s["rest_until"], "resting after being asked to slow down"
        if len(s["recent"]) >= per_hour:
            free = s["recent"][len(s["recent"]) - per_hour] + 3600
            if free > start:
                start, why = free, f"at its limit of {per_hour} requests an hour"
        wait = start - now
        if max_wait is not None and wait > max_wait:
            raise Busy(k, wait, why)
        # reserve the slot, then sleep outside the lock so other sources aren't held up
        s["next"] = start + gap * random.uniform(1.0, 1.3)
        s["recent"].append(start)
        s["total"] += 1
    if wait > 0:
        time.sleep(wait)


def slowed_down(host: str, retry_after: float | None = None, why: str | None = None) -> float:
    """The service pushed back: rest it (30 s, 1, 2, 4… min, up to an hour, or what it asked for)."""
    k = _key(host)
    with _lock:
        s = _st(k)
        s["strikes"] += 1
        s["slowdowns"] += 1
        rest = max(retry_after or 0, min(3600, 30 * 2 ** (s["strikes"] - 1)))
        s["rest_until"] = max(s["rest_until"], time.monotonic() + rest)
        s["last_problem"] = (int(time.time()), why or "asked to slow down")
        return rest


def ok(host: str) -> None:
    with _lock:
        s = _state.get(_key(host))
        if s and s["strikes"]:
            s["strikes"] = 0


def is_slow_down(host: str, status_code: int) -> bool:
    return status_code in SLOW_DOWN or (status_code == 403 and any(h in (host or "") for h in SLOW_DOWN_FORBIDDEN))


def snapshot() -> list[dict]:
    """For Settings: each source used since start-up, with its pace and current state."""
    out = []
    now = time.monotonic()
    with _lock:
        for k, s in _state.items():
            while s["recent"] and now - s["recent"][0] > 3600:
                s["recent"].popleft()
            gap, per_hour = _rule(k)
            rest = max(0.0, s["rest_until"] - now)
            out.append({"source": name_of(k), "host": k, "last_hour": len(s["recent"]), "per_hour": per_hour,
                        "every_seconds": round(gap, 2), "resting_seconds": int(rest), "total": s["total"],
                        "slowdowns": s["slowdowns"], "last_problem": s["last_problem"]})
    return sorted(out, key=lambda x: -x["total"])
