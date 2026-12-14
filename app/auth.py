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
            "SELECT u.id, u.username, u.is_admin FROM sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.token=? AND s.created>?", (token, min_created)).fetchone()
    user = dict(row) if row else None
    if len(_cache) > 5000:
        _cache.clear()
    _cache[token] = (now + _CACHE_SECONDS, user)
    return user


def prune_sessions():
    with db.session() as conn:
        conn.execute("DELETE FROM sessions WHERE created < ?", (int(time.time()) - config.SESSION_DAYS * 86400,))
