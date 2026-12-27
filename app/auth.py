"""Password hashing and session tokens."""
import hashlib
import hmac
import secrets
import time

from fastapi import Request

from . import config, db

ITERATIONS = 240_000
COOKIE = "ws_session"


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), ITERATIONS).hex()
    return f"pbkdf2${ITERATIONS}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iters, salt, digest = stored.split("$")
        test = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iters)).hex()
        return hmac.compare_digest(test, digest)
    except Exception:
        return False


def create_session(conn, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    conn.execute("INSERT INTO sessions(token,user_id,created) VALUES(?,?,?)", (token, user_id, int(time.time())))
    return token


def token_from_request(request: Request) -> str | None:
    token = request.cookies.get(COOKIE)
    if not token:
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
    if not token:
        token = request.query_params.get("token")
    return token


# Every cover, stream and API call checks the session; remember answers briefly instead of asking SQLite each time.
_cache: dict[str, tuple[float, dict | None]] = {}
_CACHE_SECONDS = 30


def forget(token: str | None = None):
    """Drop cached sessions (one token, or all after password/user changes)."""
    if token is None:
        _cache.clear()
    else:
        _cache.pop(token, None)


def user_from_request(request: Request):
    token = token_from_request(request)
    if not token:
        return None
    now = time.monotonic()
    hit = _cache.get(token)
    if hit and hit[0] > now:
        return hit[1]
    min_created = int(time.time()) - config.SESSION_DAYS * 86400
    with db.session() as conn:
        row = conn.execute(
            "SELECT u.id, u.username, u.is_admin, u.request_auto FROM sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.token=? AND s.created>? AND u.approved=1", (token, min_created)).fetchone()
    user = dict(row) if row else None
    if len(_cache) > 5000:
        _cache.clear()
    _cache[token] = (now + _CACHE_SECONDS, user)
    return user


def prune_sessions():
    with db.session() as conn:
        conn.execute("DELETE FROM sessions WHERE created < ?", (int(time.time()) - config.SESSION_DAYS * 86400,))


# ------------------------------------------------------------------ password-guessing protection
# Failed sign-ins are counted per address and per username. Too many in a short time and that address
# (or that username, when someone tries it from many addresses) has to wait before trying again.
import threading as _threading

WINDOW = 15 * 60          # count failures over this many seconds
MAX_PER_IP = 10
MAX_PER_USER = 25         # higher, so one person mistyping can't lock the account for everyone else
_fails: dict[str, list[float]] = {}
_fails_lock = _threading.Lock()


def _recent(key: str, now: float) -> list[float]:
    times = [t for t in _fails.get(key, []) if now - t < WINDOW]
    if times:
        _fails[key] = times
    else:
        _fails.pop(key, None)
    return times


def login_wait(ip: str, username: str) -> int:
    """Seconds this address/username must wait before another sign-in attempt (0 = go ahead)."""
    now = time.time()
    with _fails_lock:
        wait = 0
        for key, limit in ((f"ip:{ip}", MAX_PER_IP), (f"user:{username.lower()}", MAX_PER_USER)):
            times = _recent(key, now)
            if len(times) >= limit:
                wait = max(wait, int(times[-limit] + WINDOW - now) + 1)
        return wait


def login_failed(ip: str, username: str):
    now = time.time()
    with _fails_lock:
        for key in (f"ip:{ip}", f"user:{username.lower()}"):
            _fails.setdefault(key, []).append(now)
        if len(_fails) > 5000:  # someone spraying many addresses: drop the oldest entries
            for key in sorted(_fails, key=lambda k: _fails[k][-1])[:2500]:
                _fails.pop(key, None)


def login_succeeded(ip: str):
    with _fails_lock:
        _fails.pop(f"ip:{ip}", None)
