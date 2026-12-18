"""ListenBrainz scrobbling: each user can connect their own ListenBrainz account (with the user token from
listenbrainz.org/settings) and Waveshelf sends what they listen to.

- "Now playing" is sent when a song starts (best effort, never retried).
- A listen is queued once a song has played for half its length or 4 minutes, whichever comes first
  (ListenBrainz's own rule), and sent by a background worker. If ListenBrainz is down or asks us to
  slow down, listens wait in the queue (kept in the database, so a restart loses nothing) and are sent
  later in batches, paced by the shared rate limiter.
- A token that stops working disconnects the account and tells the user in Settings.
"""
import logging
import os
import threading
import time

import httpx

from . import db, ratelimit

log = logging.getLogger("waveshelf.scrobble")

BASE = os.environ.get("LISTENBRAINZ_URL", "https://api.listenbrainz.org").rstrip("/")
HOST = httpx.URL(BASE).host
UA = {"User-Agent": "Waveshelf ( https://github.com/zacadieux/Waveshelf )"}
BATCH = 50
MAX_ATTEMPTS = 12
_wake = threading.Event()
_started = False
_start_lock = threading.Lock()


class TokenError(Exception):
    pass


def init(conn) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    for col in ("lb_token", "lb_user", "lb_error"):
        if col not in cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT")
    conn.execute("""CREATE TABLE IF NOT EXISTS scrobble_queue (
        id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, track_id INTEGER NOT NULL,
        listened_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_try INTEGER NOT NULL DEFAULT 0)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_scrobble_due ON scrobble_queue(next_try)")


def _metadata(conn, track_id: int) -> dict | None:
    r = conn.execute(
        "SELECT t.title, t.track_no, t.duration, t.mb_recording_id, COALESCE(t.artist_credit, a.name) AS artist, "
        "al.title AS album, al.mb_release_id, a.mbid AS artist_mbid FROM tracks t JOIN artists a ON a.id=t.artist_id "
        "JOIN albums al ON al.id=t.album_id WHERE t.id=?", (track_id,)).fetchone()
    if not r or not r["title"] or not r["artist"]:
        return None
    info = {"media_player": "Waveshelf", "submission_client": "Waveshelf", "submission_client_version": "1"}
    if r["duration"]:
        info["duration_ms"] = int(r["duration"] * 1000)
    if r["track_no"]:
        info["tracknumber"] = str(r["track_no"])
    if r["mb_recording_id"]:
        info["recording_mbid"] = r["mb_recording_id"]
    if r["mb_release_id"]:
        info["release_mbid"] = r["mb_release_id"]
    if r["artist_mbid"]:
        info["artist_mbids"] = [r["artist_mbid"]]
    meta = {"artist_name": r["artist"], "track_name": r["title"], "additional_info": info}
    if r["album"] and r["album"].lower() not in ("unknown album", "singles"):
        meta["release_name"] = r["album"]
    return meta


def _post(token: str, body: dict, max_wait: float | None = None) -> None:
    ratelimit.acquire(HOST, max_wait=max_wait)
    try:
        resp = httpx.post(f"{BASE}/1/submit-listens", json=body, timeout=20,
                          headers={**UA, "Authorization": f"Token {token}"})
    except httpx.HTTPError as exc:
        ratelimit.slowed_down(HOST, why=f"couldn't connect ({exc.__class__.__name__})")
        raise
    if resp.status_code == 401:
        raise TokenError("ListenBrainz no longer accepts this token. Connect again with your current token.")
    if resp.status_code == 429 or resp.status_code >= 500:
        retry = resp.headers.get("Retry-After") or resp.headers.get("X-RateLimit-Reset-In")
        ratelimit.slowed_down(HOST, float(retry) if retry and retry.replace(".", "", 1).isdigit() else None,
                              f"answered {resp.status_code}")
        raise httpx.HTTPStatusError("busy", request=resp.request, response=resp)
    if resp.status_code >= 400:
        raise ValueError(f"ListenBrainz refused the listen ({resp.status_code}): {resp.text[:200]}")
    ratelimit.ok(HOST)


def validate(token: str) -> str:
    """The ListenBrainz user name for this token. Raises TokenError for a wrong token."""
    token = token.strip()
    if not token:
        raise TokenError("Paste your ListenBrainz user token.")
    ratelimit.acquire(HOST, max_wait=15)
    try:
        resp = httpx.get(f"{BASE}/1/validate-token", timeout=15, headers={**UA, "Authorization": f"Token {token}"})
        data = resp.json()
    except (httpx.HTTPError, ValueError):
        raise TokenError("Couldn't reach ListenBrainz. Try again in a minute.")
    if resp.status_code >= 500 or resp.status_code == 429:
        raise TokenError("ListenBrainz is busy. Try again in a minute.")
    if not data.get("valid"):
        raise TokenError("That token wasn't accepted. Copy the user token from listenbrainz.org/settings.")
    return data.get("user_name") or "?"


def now_playing(user_id: int, track_id: int) -> None:
    """Best effort, in the background: tell ListenBrainz what's playing now."""
    def run():
        with db.session() as conn:
            u = conn.execute("SELECT lb_token FROM users WHERE id=?", (user_id,)).fetchone()
            meta = _metadata(conn, track_id) if u and u["lb_token"] else None
        if not meta:
            return
        try:
            _post(u["lb_token"], {"listen_type": "playing_now", "payload": [{"track_metadata": meta}]}, max_wait=5)
        except Exception as exc:  # it's only "now playing": never retried
            log.debug("Now playing not sent: %s", exc)
    threading.Thread(target=run, daemon=True).start()


def enqueue(user_id: int, track_id: int, listened_at: int) -> bool:
    with db.session() as conn:
        u = conn.execute("SELECT lb_token FROM users WHERE id=?", (user_id,)).fetchone()
        if not u or not u["lb_token"]:
            return False
        # The same song can't be listened to twice in the same minute: ignore repeats from flaky reconnects.
        if conn.execute("SELECT 1 FROM scrobble_queue WHERE user_id=? AND track_id=? AND ABS(listened_at-?)<60",
                        (user_id, track_id, listened_at)).fetchone():
            return True
        conn.execute("INSERT INTO scrobble_queue(user_id,track_id,listened_at) VALUES(?,?,?)", (user_id, track_id, listened_at))
    start()
    _wake.set()
    return True


def pending(user_id: int) -> int:
    with db.session() as conn:
        return conn.execute("SELECT COUNT(*) FROM scrobble_queue WHERE user_id=?", (user_id,)).fetchone()[0]


def send_due() -> int:
    """Send listens that are due. Returns how many were sent."""
    sent = 0
    now = int(time.time())
    with db.session() as conn:
        users = [r[0] for r in conn.execute("SELECT DISTINCT user_id FROM scrobble_queue WHERE next_try<=?", (now,))]
    for uid in users:
        with db.session() as conn:
            u = conn.execute("SELECT lb_token FROM users WHERE id=?", (uid,)).fetchone()
            if not u or not u["lb_token"]:
                conn.execute("DELETE FROM scrobble_queue WHERE user_id=?", (uid,))
                continue
            items = conn.execute("SELECT id, track_id, listened_at, attempts FROM scrobble_queue WHERE user_id=? "
                                 "AND next_try<=? ORDER BY listened_at LIMIT ?", (uid, now, BATCH)).fetchall()
            payload, ids, unknown = [], [], []
            for it in items:
                meta = _metadata(conn, it["track_id"])
                if meta:
                    payload.append({"listened_at": it["listened_at"], "track_metadata": meta})
                    ids.append(it["id"])
                else:
                    unknown.append(it["id"])  # the song was removed from the library meanwhile
            if unknown:
                conn.execute(f"DELETE FROM scrobble_queue WHERE id IN ({','.join('?' * len(unknown))})", unknown)
        if not payload:
            continue
        try:
            _post(u["lb_token"], {"listen_type": "single" if len(payload) == 1 else "import", "payload": payload}, max_wait=60)
        except TokenError as exc:
            with db.session() as conn:
                conn.execute("UPDATE users SET lb_token=NULL, lb_error=? WHERE id=?", (str(exc), uid))
                conn.execute("DELETE FROM scrobble_queue WHERE user_id=?", (uid,))
            log.warning("ListenBrainz token for user %s stopped working; disconnected", uid)
            continue
        except ValueError as exc:  # ListenBrainz rejected these listens: they'll never be accepted
            log.warning("%s", exc)
            with db.session() as conn:
                conn.execute(f"DELETE FROM scrobble_queue WHERE id IN ({','.join('?' * len(ids))})", ids)
            continue
        except Exception:  # down, busy or unreachable: try these again later
            with db.session() as conn:
                for it in items:
                    tries = it["attempts"] + 1
                    if tries >= MAX_ATTEMPTS and time.time() - it["listened_at"] > 14 * 86400:
                        conn.execute("DELETE FROM scrobble_queue WHERE id=?", (it["id"],))
                    else:
                        conn.execute("UPDATE scrobble_queue SET attempts=?, next_try=? WHERE id=?",
                                     (tries, now + min(3600, 30 * 2 ** min(tries, 7)), it["id"]))
            continue
        with db.session() as conn:
            conn.execute(f"DELETE FROM scrobble_queue WHERE id IN ({','.join('?' * len(ids))})", ids)
        sent += len(ids)
    return sent


def _worker():
    while True:
        try:
            send_due()
        except Exception:
            log.exception("Scrobbling failed")
        _wake.wait(60)
        _wake.clear()
        time.sleep(2)  # gather listens that arrive together into one request


def start() -> None:
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_worker, daemon=True, name="scrobble").start()


def status(user_id: int) -> dict:
    with db.session() as conn:
        u = conn.execute("SELECT lb_token, lb_user, lb_error FROM users WHERE id=?", (user_id,)).fetchone()
        queued = conn.execute("SELECT COUNT(*), MIN(next_try) FROM scrobble_queue WHERE user_id=?", (user_id,)).fetchone()
    return {"connected": bool(u and u["lb_token"]), "user": u["lb_user"] if u else None,
            "error": u["lb_error"] if u else None, "queued": queued[0], "retry_at": queued[1] if queued[0] else None,
            "server": BASE}


def connect(user_id: int, token: str) -> str:
    name = validate(token)
    with db.session() as conn:
        conn.execute("UPDATE users SET lb_token=?, lb_user=?, lb_error=NULL WHERE id=?", (token.strip(), name, user_id))
    start()
    return name


def disconnect(user_id: int) -> None:
    with db.session() as conn:
        conn.execute("UPDATE users SET lb_token=NULL, lb_user=NULL, lb_error=NULL WHERE id=?", (user_id,))
        conn.execute("DELETE FROM scrobble_queue WHERE user_id=?", (user_id,))

