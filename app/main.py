"""Waveshelf — self-hosted music & podcast streaming server."""
import json
import asyncio
import hashlib
import logging
import os
import re
import shutil
import threading
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from pydantic import BaseModel

from . import artists as artist_merge, auth, backup, config, db, dedupe, edits, flags, images, loudness, lyrics, mixes, releases, metadata, music_requests, playlist_files, podcast_recs, podcast_sources, podcasts, ratelimit, scanner, scrobble, smart

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("waveshelf")
STATIC = os.path.join(os.path.dirname(__file__), "static")
FFMPEG = shutil.which("ffmpeg")
MIME = {"mp3": "audio/mpeg", "flac": "audio/flac", "m4a": "audio/mp4", "mp4": "audio/mp4", "aac": "audio/aac",
        "ogg": "audio/ogg", "oga": "audio/ogg", "opus": "audio/ogg", "wav": "audio/wav", "wma": "audio/x-ms-wma",
        "aif": "audio/aiff", "aiff": "audio/aiff", "alac": "audio/mp4", "ape": "audio/x-ape", "wv": "audio/x-wavpack"}


async def background_loop():
    """Periodic library re-scan and podcast refresh."""
    while True:
        await asyncio.sleep(60)
        try:
            with db.session() as conn:
                last_scan = int(db.get_meta(conn, "last_scan", 0))
                last_pod = int(db.get_meta(conn, "last_podcast_refresh", 0))
            now = time.time()
            if config.SCAN_INTERVAL_MIN and now - last_scan > config.SCAN_INTERVAL_MIN * 60 and not scanner.status["running"]:
                threading.Thread(target=scanner.scan, daemon=True).start()
            if config.PODCAST_REFRESH_HOURS and now - last_pod > config.PODCAST_REFRESH_HOURS * 3600:
                threading.Thread(target=podcasts.refresh_all, daemon=True).start()
            if int(now) % 86400 < 60:
                auth.prune_sessions()
            with db.session() as conn:
                backup_due = backup.due(conn)
                releases_due = releases.due(conn) and not metadata.status.get("running") and not scanner.status["running"]
            if releases_due:
                threading.Thread(target=releases.run, daemon=True).start()
            if backup_due:
                threading.Thread(target=_safe_backup, daemon=True).start()
        except Exception:
            log.exception("Background loop error")


def _safe_backup():
    try:
        backup.make()
    except Exception:
        log.exception("Database backup failed")


@asynccontextmanager
async def lifespan(_app):
    db.init()
    with db.session() as conn:
        fresh = not conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if fresh and backup.listing():
        log.warning("The database has no accounts, but there are backups in %s. If Waveshelf ran here before, "
                    "its data folder may not have been mounted (a drive that wasn't ready, a changed path). "
                    "Check that before creating a new account, or restore a backup from the sign-in page.",
                    backup.DIR)
    log.info("Music folders: %s | data: %s | ffmpeg: %s", config.MUSIC_DIRS, config.DATA_DIR, FFMPEG or "not found")
    metadata.start()
    threading.Thread(target=podcasts.trim_all, daemon=True).start()  # apply the episode limit to existing shows
    threading.Thread(target=artist_merge.run, daemon=True).start()  # merge artist spellings already in the library
    scrobble.start()  # sends listens still waiting from before a restart
    music_requests.start()  # carries on with requests left from before a restart
    # Hooks that only matter when files changed skip quiet rescans.
    scanner.after_scan.append(lambda: scanner.status.get("changed") and flags.tidy())
    scanner.after_scan.append(loudness.start)
    scanner.after_scan.append(lambda: scanner.status.get("changed") and mixes.forget())
    loudness.start()
    if config.SCAN_ON_START:
        threading.Thread(target=scanner.scan, daemon=True).start()
    elif config.METADATA_LOOKUP:
        metadata.kick()
    task = asyncio.create_task(background_loop())
    yield
    task.cancel()


def _install_fast_json():
    """FastAPI runs every response through jsonable_encoder, which copies each dict and checks every value's
    type the slow way: two thirds of the time for a list of 5,000 songs. Waveshelf's responses are almost all
    plain JSON already (rows from the database), so check that quickly and skip the copy; anything else
    (models, dates, sets) still goes the normal way."""
    import fastapi.routing as routing
    from fastapi.encoders import jsonable_encoder as slow
    scalars = (str, int, float, bool, type(None))

    def plain(obj) -> bool:
        stack = [obj]
        while stack:
            o = stack.pop()
            t = type(o)
            if t in scalars:
                continue
            if t is dict:
                for k, v in o.items():
                    if type(k) is not str:
                        return False
                    if type(v) not in scalars:
                        stack.append(v)
            elif t is list or t is tuple:
                stack.extend(o)
            else:
                return False
        return True

    def fast(obj, *args, **kwargs):
        if not args and not kwargs and plain(obj):
            return obj
        return slow(obj, *args, **kwargs)

    if getattr(routing, "jsonable_encoder", None) is slow:
        routing.jsonable_encoder = fast


_install_fast_json()
app = FastAPI(title=config.APP_NAME, lifespan=lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json")


# ---------------------------------------------------------------- helpers
def current_user(request: Request) -> dict:
    user = auth.user_from_request(request)
    if not user:
        raise HTTPException(401, "Not signed in")
    return user


def admin_user(user: dict = Depends(current_user)) -> dict:
    if not user["is_admin"]:
        raise HTTPException(403, "Admins only")
    return user


TRACK_SQL = """
SELECT t.id, t.title, t.duration, t.track_no, t.disc_no, t.year, t.genre, t.format, t.added_at, t.lufs,
       t.lead_trim, t.tail_trim,
       a.id AS artist_id, COALESCE(t.artist_credit, a.name) AS artist, al.id AS album_id, al.title AS album,
       aa.name AS album_artist, (l.track_id IS NOT NULL) AS liked
FROM tracks t
JOIN artists a ON a.id = t.artist_id
JOIN albums al ON al.id = t.album_id
JOIN artists aa ON aa.id = al.artist_id
LEFT JOIN likes l ON l.track_id = t.id AND l.user_id = ?
"""

ALBUM_SQL = """
SELECT al.id, al.title, al.year, al.added_at, al.release_type, al.secondary_types, al.label, al.genre,
       al.release_date, al.mb_status, al.mb_release_id, al.sort_title, a.id AS artist_id, a.name AS artist, a.sort_name AS artist_sort,
       COUNT(t.id) AS track_count, COALESCE(SUM(t.duration), 0) AS duration
FROM albums al JOIN artists a ON a.id = al.artist_id JOIN tracks t ON t.album_id = al.id
"""

EPISODE_SQL = """
SELECT e.id, e.podcast_id, e.title, e.description, e.pub_date, e.duration, e.image_url,
       e.local_path IS NOT NULL AS downloaded, e.download_status, p.title AS podcast_title,
       COALESCE(ep.position, 0) AS position, COALESCE(ep.completed, 0) AS completed
FROM episodes e JOIN podcasts p ON p.id = e.podcast_id
LEFT JOIN episode_progress ep ON ep.episode_id = e.id AND ep.user_id = ?
"""


def rows(cur) -> list[dict]:
    out = []
    for r in cur.fetchall():
        d = dict(r)
        for k in ("liked", "downloaded", "completed"):
            if k in d:
                d[k] = bool(d[k])
        out.append(d)
    return out


def range_file(request: Request, path: str, media_type: str) -> Response:
    try:
        size = os.path.getsize(path)
    except OSError:
        raise HTTPException(404, "File missing on disk")
    header = request.headers.get("range")
    start, end, status_code = 0, size - 1, 200
    if header and header.startswith("bytes="):
        first, _, last = header[6:].split(",")[0].strip().partition("-")
        try:
            if first == "":
                start = max(size - int(last), 0)
            else:
                start = int(first)
                end = min(int(last), size - 1) if last else size - 1
        except ValueError:
            start, end = 0, size - 1
        if start > end or start >= size:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        status_code = 206

    def body():
        with open(path, "rb") as fh:
            fh.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = fh.read(min(1 << 16, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1), "Cache-Control": "private, max-age=3600"}
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(body(), status_code=status_code, media_type=media_type, headers=headers)


def placeholder_svg(label: str, seed: str) -> Response:
    h = int(hashlib.md5(seed.encode()).hexdigest()[:6], 16)
    # Muted, sleeve-like colours (oxblood, moss, slate, ochre…) that sit well on the walnut theme.
    hue1 = (h % 360)
    hue2 = (hue1 + 25) % 360
    words = [w for w in label.replace("&", " ").split() if w[:1].isalnum()]
    initials = "".join(w[0] for w in words[:2]).upper() or "♪"
    initials = initials.replace("<", "").replace("&", "")
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 300">
<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
<stop offset="0" stop-color="hsl({hue1},32%,36%)"/><stop offset="1" stop-color="hsl({hue2},30%,20%)"/></linearGradient></defs>
<rect width="300" height="300" fill="url(#g)"/>
<rect x="18" y="18" width="264" height="264" fill="none" stroke="rgba(240,232,220,.18)" stroke-width="2"/>
<text x="34" y="262" font-family="Arial Narrow,Avenir Next Condensed,system-ui,sans-serif" font-size="96"
 font-weight="700" letter-spacing="-4" fill="rgba(240,232,220,.82)">{initials}</text></svg>"""
    # Short cache: real artwork may arrive from the online lookup shortly.
    return Response(svg, media_type="image/svg+xml", headers={"Cache-Control": "no-cache"})


# ---------------------------------------------------------------- auth
class Credentials(BaseModel):
    username: str
    password: str


def _login_response(conn, user_id: int) -> JSONResponse:
    token = auth.create_session(conn, user_id)
    u = conn.execute("SELECT id, username, is_admin FROM users WHERE id=?", (user_id,)).fetchone()
    resp = JSONResponse({"user": dict(u), "token": token})
    resp.set_cookie(auth.COOKIE, token, max_age=config.SESSION_DAYS * 86400, httponly=True,
                    samesite="lax", secure=config.COOKIE_SECURE)
    return resp


def _name_taken(conn, name: str) -> bool:
    """Usernames are matched ignoring capitals when signing in, so "Zac" and "zac" can't both exist."""
    return bool(conn.execute("SELECT 1 FROM users WHERE username=? COLLATE NOCASE", (name.strip(),)).fetchone())


def _validate(c: Credentials):
    if len(c.username.strip()) < 2 or len(c.password) < 6:
        raise HTTPException(400, "Username needs 2+ characters and password 6+ characters")


@app.get("/api/status")
def status_public():
    with db.session() as conn:
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    return {"needs_setup": users == 0, "allow_signup": config.ALLOW_SIGNUP, "app_name": config.APP_NAME}


@app.post("/api/setup")
def setup(c: Credentials):
    _validate(c)
    with db.session() as conn:
        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
            raise HTTPException(400, "Setup already done")
        uid = conn.execute("INSERT INTO users(username,pw_hash,is_admin,created) VALUES(?,?,1,?)",
                           (c.username.strip(), auth.hash_password(c.password), int(time.time()))).lastrowid
        return _login_response(conn, uid)


SIGNUPS_PER_IP = 3        # account requests from one address per hour
MAX_WAITING = 25          # accounts waiting for approval at once
_signups: dict[str, list[float]] = {}


@app.post("/api/signup")
def signup(c: Credentials, request: Request):
    """New accounts wait until an admin approves them (Settings → Users)."""
    if not config.ALLOW_SIGNUP:
        raise HTTPException(403, "Sign-up is turned off; ask an admin for an account")
    _validate(c)
    ip = request.client.host if request.client else "?"
    now = time.time()
    recent = [t for t in _signups.get(ip, []) if now - t < 3600]
    if len(recent) >= SIGNUPS_PER_IP:
        raise HTTPException(429, "Too many account requests from here. Try again in an hour.")
    with db.session() as conn:
        if _name_taken(conn, c.username):
            raise HTTPException(400, "That username is taken")
        if conn.execute("SELECT COUNT(*) FROM users WHERE approved=0").fetchone()[0] >= MAX_WAITING:
            raise HTTPException(429, "Lots of accounts are already waiting for approval. Try again later.")
        _signups[ip] = recent + [now]
        if len(_signups) > 2000:
            _signups.clear()
        conn.execute("INSERT INTO users(username,pw_hash,is_admin,created,approved) VALUES(?,?,0,?,0)",
                     (c.username.strip(), auth.hash_password(c.password), int(time.time())))
    return {"pending": True, "message": "Account created. An admin needs to approve it before you can sign in."}


@app.post("/api/login")
def login(c: Credentials, request: Request):
    ip = request.client.host if request.client else "?"
    name = c.username.strip()
    wait = auth.login_wait(ip, name)
    if wait:
        minutes = max(1, round(wait / 60))
        raise HTTPException(429, f"Too many wrong passwords. Try again in {minutes} minute{'s' if minutes != 1 else ''}.",
                            headers={"Retry-After": str(wait)})
    with db.session() as conn:
        row = conn.execute("SELECT id, pw_hash, approved FROM users WHERE username=? COLLATE NOCASE", (name,)).fetchone()
        if not row or not auth.verify_password(c.password, row["pw_hash"]):
            auth.login_failed(ip, name)
            time.sleep(0.5)
            raise HTTPException(401, "Wrong username or password")
        if not row["approved"]:
            raise HTTPException(403, "Your account is waiting for an admin to approve it.")
        auth.login_succeeded(ip)
        return _login_response(conn, row["id"])


@app.post("/api/logout")
def logout(request: Request):
    token = auth.token_from_request(request)
    if token:
        with db.session() as conn:
            conn.execute("DELETE FROM sessions WHERE token=?", (token,))
        auth.forget(token)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE)
    return resp


@app.get("/api/me")
def me(user=Depends(current_user)):
    with db.session() as conn:
        lb = conn.execute("SELECT lb_token IS NOT NULL FROM users WHERE id=?", (user["id"],)).fetchone()
        pending = conn.execute("SELECT COUNT(*) FROM users WHERE approved=0").fetchone()[0] if user["is_admin"] else 0
    return {**user, "is_admin": bool(user["is_admin"]), "transcoding": bool(FFMPEG), "listenbrainz": bool(lb and lb[0]),
            "requests": config.REQUESTS, "pending_users": pending}


class PasswordChange(BaseModel):
    current: str
    new: str


@app.put("/api/me/password")
def change_password(body: PasswordChange, request: Request, user=Depends(current_user)):
    if len(body.new) < 6:
        raise HTTPException(400, "New password needs 6+ characters")
    with db.session() as conn:
        row = conn.execute("SELECT pw_hash FROM users WHERE id=?", (user["id"],)).fetchone()
        if not auth.verify_password(body.current, row["pw_hash"]):
            raise HTTPException(400, "Current password is wrong")
        conn.execute("UPDATE users SET pw_hash=? WHERE id=?", (auth.hash_password(body.new), user["id"]))
        # Sign out every other device that was using the old password.
        conn.execute("DELETE FROM sessions WHERE user_id=? AND token<>?", (user["id"], auth.token_from_request(request) or ""))
    auth.forget()
    return {"ok": True}


# ---------------------------------------------------------------- library
@app.get("/api/home")
def home(user=Depends(current_user)):
    uid = user["id"]
    with db.session() as conn:
        recent_albums = rows(conn.execute(
            ALBUM_SQL + " WHERE al.id IN (SELECT id FROM albums ORDER BY added_at DESC, id DESC LIMIT 12)"
            " GROUP BY al.id ORDER BY al.added_at DESC, al.id DESC"))
        random_albums = rows(conn.execute(
            ALBUM_SQL + " WHERE al.id IN (SELECT id FROM albums ORDER BY RANDOM() LIMIT 12) GROUP BY al.id"))
        recent_plays = rows(conn.execute(
            TRACK_SQL + " JOIN (SELECT track_id, MAX(played_at) last FROM (SELECT track_id, played_at FROM plays "
            "WHERE user_id=? ORDER BY played_at DESC LIMIT 300) GROUP BY track_id) p "
            "ON p.track_id = t.id ORDER BY p.last DESC LIMIT 12", (uid, uid)))
        top = rows(conn.execute(
            TRACK_SQL + " JOIN (SELECT track_id, COUNT(*) n FROM plays WHERE user_id=? AND played_at>? GROUP BY track_id "
            "ORDER BY n DESC LIMIT 20) p ON p.track_id = t.id ORDER BY p.n DESC", (uid, uid, int(time.time()) - 30 * 86400)))
        episodes = rows(conn.execute(
            EPISODE_SQL + " WHERE e.podcast_id IN (SELECT podcast_id FROM subscriptions WHERE user_id=?) "
            "ORDER BY e.pub_date DESC LIMIT 8", (uid, uid)))
        counts = conn.execute("SELECT (SELECT COUNT(*) FROM tracks), (SELECT COUNT(*) FROM albums), "
                              "(SELECT COUNT(*) FROM artists WHERE id IN (SELECT artist_id FROM albums))").fetchone()
    return {"recent_albums": recent_albums, "random_albums": random_albums, "recent_plays": recent_plays,
            "top_tracks": top, "episodes": episodes, "new_releases": _releases_for(uid, 12),
            "mixes": [{k: v for k, v in m.items() if k != "ids"} for m in mixes.build(conn, uid)],
            "counts": {"tracks": counts[0], "albums": counts[1], "artists": counts[2]}}


@app.get("/api/artists")
def artists(user=Depends(current_user)):
    with db.session() as conn:
        return rows(conn.execute(
            "SELECT a.id, a.name, a.sort_name, a.artist_type, a.image_path IS NOT NULL AS has_image, COUNT(DISTINCT al.id) AS album_count "
            "FROM artists a JOIN albums al ON al.artist_id = a.id GROUP BY a.id "
            "ORDER BY COALESCE(a.sort_name, a.name) COLLATE NOCASE"))


@app.get("/api/artists/{artist_id}")
def artist(artist_id: int, user=Depends(current_user)):
    with db.session() as conn:
        a = conn.execute("SELECT id, name, sort_name, mbid, artist_type, area, begin_year, end_year, genres, bio, bio_url, "
                         "image_path IS NOT NULL AS has_image FROM artists WHERE id=?", (artist_id,)).fetchone()
        if not a:
            raise HTTPException(404, "Artist not found")
        albums = rows(conn.execute(ALBUM_SQL + " WHERE al.artist_id=? GROUP BY al.id ORDER BY al.year DESC, al.sort_title",
                                   (artist_id,)))
        appears = rows(conn.execute(ALBUM_SQL + " WHERE al.artist_id<>? AND al.id IN "
                                    "(SELECT album_id FROM tracks WHERE artist_id=?) GROUP BY al.id ORDER BY al.year DESC",
                                    (artist_id, artist_id)))
        tracks = rows(conn.execute(
            TRACK_SQL + " WHERE t.artist_id=? OR al.artist_id=? "
            "ORDER BY (SELECT COUNT(*) FROM plays p WHERE p.track_id=t.id) DESC, al.year DESC, t.disc_no, t.track_no",
            (user["id"], artist_id, artist_id)))
    return {**dict(a), "albums": albums, "appears_on": appears, "tracks": tracks}


@app.get("/api/albums")
def albums(sort: str = "recent", type: str | None = None, limit: int = 5000, offset: int = 0,
           user=Depends(current_user)):
    order = {"recent": "al.added_at DESC, al.id DESC", "name": "COALESCE(al.sort_title, al.title) COLLATE NOCASE",
             "artist": "COALESCE(a.sort_name, a.name) COLLATE NOCASE, al.year, al.sort_title COLLATE NOCASE",
             "year": "al.year IS NULL, al.year DESC, al.sort_title COLLATE NOCASE",
             "random": "RANDOM()"}.get(sort, "al.added_at DESC")
    where = {"album": "WHERE al.release_type='Album' AND al.secondary_types IS NULL",
             "single": "WHERE al.release_type IN ('Single','EP')",
             "compilation": "WHERE al.secondary_types LIKE '%Compilation%' OR a.name='Various Artists'",
             "live": "WHERE al.secondary_types LIKE '%Live%'",
             "soundtrack": "WHERE al.secondary_types LIKE '%Soundtrack%'"}.get(type or "", "")
    with db.session() as conn:
        return rows(conn.execute(ALBUM_SQL + f" {where} GROUP BY al.id ORDER BY {order} LIMIT ? OFFSET ?", (limit, offset)))


@app.get("/api/albums/{album_id}")
def album(album_id: int, user=Depends(current_user)):
    with db.session() as conn:
        a = conn.execute(ALBUM_SQL + " WHERE al.id=? GROUP BY al.id", (album_id,)).fetchone()
        if not a:
            raise HTTPException(404, "Album not found")
        tracks = rows(conn.execute(TRACK_SQL + " WHERE t.album_id=? ORDER BY t.disc_no, t.track_no, t.path",
                                   (user["id"], album_id)))
        more = rows(conn.execute(ALBUM_SQL + " WHERE al.artist_id=? AND al.id<>? GROUP BY al.id "
                                 "ORDER BY al.year IS NULL, al.year DESC, al.sort_title LIMIT 12", (a["artist_id"], album_id)))
    return {**dict(a), "tracks": tracks, "more": more}


@app.get("/api/artists/{artist_id}/similar")
def similar_artists(artist_id: int, user=Depends(current_user)):
    """Artists in your library like this one: sharing its genres, and played around the same time
    as it (by anyone on this server). Only artists with at least one album of their own."""
    with db.session() as conn:
        genres = [r[0] for r in conn.execute(
            "SELECT LOWER(COALESCE(t.genre, al.genre)) AS g FROM tracks t JOIN albums al ON al.id=t.album_id "
            "WHERE (t.artist_id=? OR al.artist_id=?) AND g IS NOT NULL AND g<>'' GROUP BY g ORDER BY COUNT(*) DESC LIMIT 3",
            (artist_id, artist_id))]
        score: dict[int, float] = {}
        if genres:
            q = ",".join("?" * len(genres))
            for r in conn.execute(
                    f"SELECT al.artist_id, COUNT(*) FROM tracks t JOIN albums al ON al.id=t.album_id "
                    f"WHERE LOWER(COALESCE(t.genre, al.genre)) IN ({q}) AND al.artist_id<>? GROUP BY al.artist_id",
                    (*genres, artist_id)):
                score[r[0]] = score.get(r[0], 0) + min(r[1], 30) / 30 * 2  # same genre: up to 2 points
        # Listened to within an hour of this artist (the last 3000 plays of them).
        for r in conn.execute(
                "WITH mine AS (SELECT p.user_id, p.played_at FROM plays p JOIN tracks t ON t.id=p.track_id "
                "  JOIN albums al ON al.id=t.album_id WHERE al.artist_id=? ORDER BY p.played_at DESC LIMIT 3000) "
                "SELECT al.artist_id, COUNT(*) FROM mine m JOIN plays p ON p.user_id=m.user_id "
                "  AND p.played_at BETWEEN m.played_at-3600 AND m.played_at+3600 "
                "JOIN tracks t ON t.id=p.track_id JOIN albums al ON al.id=t.album_id "
                "WHERE al.artist_id<>? GROUP BY al.artist_id", (artist_id, artist_id)):
            score[r[0]] = score.get(r[0], 0) + min(r[1], 40) / 40 * 3  # played together: up to 3 points
        for bad in conn.execute("SELECT id FROM artists WHERE LOWER(name) IN ('various artists', 'unknown artist')"):
            score.pop(bad[0], None)
        top = sorted(score, key=lambda k: -score[k])[:12]
        if not top:
            return []
        found = {r["id"]: r for r in rows(conn.execute(
            f"SELECT a.id, a.name, a.image_path IS NOT NULL AS has_image, COUNT(DISTINCT al.id) AS album_count "
            f"FROM artists a JOIN albums al ON al.artist_id=a.id WHERE a.id IN ({','.join('?' * len(top))}) GROUP BY a.id", top))}
    return [found[i] for i in top if i in found]


@app.get("/api/tracks/{track_id}/info")
def track_info(track_id: int, user=Depends(current_user)):
    """Details about a song's file and your listening, for the Song info window."""
    with db.session() as conn:
        t = conn.execute("SELECT t.*, COALESCE(t.artist_credit, a.name) AS artist, al.title AS album "
                         "FROM tracks t JOIN artists a ON a.id=t.artist_id JOIN albums al ON al.id=t.album_id WHERE t.id=?",
                         (track_id,)).fetchone()
        if not t:
            raise HTTPException(404, "Song not found")
        mine = conn.execute("SELECT COUNT(*), MIN(played_at), MAX(played_at) FROM plays WHERE user_id=? AND track_id=?",
                            (user["id"], track_id)).fetchone()
        everyone = conn.execute("SELECT COUNT(*) FROM plays WHERE track_id=?", (track_id,)).fetchone()[0]
        liked = conn.execute("SELECT created FROM likes WHERE user_id=? AND track_id=?", (user["id"], track_id)).fetchone()
        in_playlists = [r[0] for r in conn.execute(
            "SELECT DISTINCT p.name FROM playlists p JOIN playlist_tracks pt ON pt.playlist_id=p.id "
            "WHERE p.user_id=? AND pt.track_id=? ORDER BY p.name", (user["id"], track_id))]
    audio = {}
    try:
        import mutagen
        f = mutagen.File(t["path"])
        info = getattr(f, "info", None)
        if info is not None:
            for key in ("bitrate", "sample_rate", "channels", "bits_per_sample"):
                v = getattr(info, key, None)
                if v:
                    audio[key] = int(v)
            if getattr(info, "bitrate_mode", None) is not None:
                audio["vbr"] = "VBR" in str(info.bitrate_mode) or "ABR" in str(info.bitrate_mode)
    except Exception:
        pass
    out = {"id": t["id"], "title": t["title"], "artist": t["artist"], "album": t["album"], "format": (t["format"] or "").upper(),
           "size": t["size"], "duration": t["duration"], "added_at": t["added_at"], "year": t["year"], "genre": t["genre"],
           "plays": mine[0], "first_played": mine[1], "last_played": mine[2], "plays_everyone": everyone,
           "liked_at": liked[0] if liked else None, "playlists": in_playlists, **audio}
    if user["is_admin"]:
        out["path"] = playlist_files.relative_path(t["path"])
    return out


@app.get("/api/tracks")
def tracks(sort: str = "title", limit: int = 200, offset: int = 0, user=Depends(current_user)):
    limit = max(1, min(limit, 5000))
    order = {"title": "t.title COLLATE NOCASE",
             "artist": "COALESCE(a.sort_name, a.name) COLLATE NOCASE, al.year, al.sort_title, t.disc_no, t.track_no",
             "album": "COALESCE(al.sort_title, al.title) COLLATE NOCASE, t.disc_no, t.track_no",
             "recent": "t.added_at DESC, t.id DESC",
             "random": "RANDOM()"}.get(sort, "t.title")
    with db.session() as conn:
        total = conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
        items = rows(conn.execute(TRACK_SQL + f" ORDER BY {order} LIMIT ? OFFSET ?", (user["id"], limit, offset)))
    return {"total": total, "items": items}


@app.get("/api/radio")
def radio(seed_track: int | None = None, genre: str | None = None, limit: int = 50, user=Depends(current_user)):
    """A shuffled mix: same genre / artist as a seed track, or the whole library."""
    with db.session() as conn:
        if seed_track:
            seed = conn.execute("SELECT genre, artist_id FROM tracks WHERE id=?", (seed_track,)).fetchone()
            if seed:
                genre = genre or seed["genre"]
                items = rows(conn.execute(TRACK_SQL + " WHERE t.id<>? AND (t.genre=? OR t.artist_id=?) ORDER BY RANDOM() LIMIT ?",
                                          (user["id"], seed_track, genre, seed["artist_id"], limit)))
                if len(items) >= 10:
                    return items
        if genre:
            return rows(conn.execute(TRACK_SQL + " WHERE t.genre=? ORDER BY RANDOM() LIMIT ?", (user["id"], genre, limit)))
        return rows(conn.execute(TRACK_SQL + " ORDER BY RANDOM() LIMIT ?", (user["id"], limit)))


@app.get("/api/search")
def search(q: str, user=Depends(current_user)):
    q = q.strip()[:200]
    if not db.fold(q):
        return {"tracks": [], "albums": [], "artists": [], "playlists": [], "podcasts": [], "episodes": []}
    uid = user["id"]
    with db.session() as conn:
        # ws_score: every word must appear (any order, accents/punctuation ignored); best matches first.
        tracks_ = rows(conn.execute(
            "SELECT * FROM (" + TRACK_SQL.replace("SELECT t.id,", "SELECT ws_score(?, t.title, COALESCE(t.artist_credit, a.name), al.title, aa.name) AS score, t.id,", 1)
            + ") WHERE score > 0 ORDER BY score DESC, title LIMIT 50", (q, uid)))
        albums_ = rows(conn.execute(
            "SELECT * FROM (" + ALBUM_SQL.replace("SELECT al.id,", "SELECT ws_score(?, al.title, a.name) AS score, al.id,", 1)
            + " GROUP BY al.id) WHERE score > 0 ORDER BY score DESC, year DESC LIMIT 24", (q,)))
        artists_ = rows(conn.execute(
            "SELECT a.id, a.name, MIN(al.id) AS cover_album, ws_score(?, a.name) AS score FROM artists a "
            "JOIN albums al ON al.artist_id=a.id WHERE ws_score(?, a.name) > 0 GROUP BY a.id ORDER BY score DESC LIMIT 24",
            (q, q)))
        playlists_ = rows(conn.execute("SELECT id, name FROM playlists WHERE user_id=? AND ws_score(?, name) > 0 "
                                       "ORDER BY ws_score(?, name) DESC LIMIT 12", (uid, q, q)))
        pods = rows(conn.execute("SELECT p.id, p.title, p.author, p.image_url FROM podcasts p JOIN subscriptions s "
                                 "ON s.podcast_id=p.id AND s.user_id=? WHERE ws_score(?, p.title, p.author) > 0 "
                                 "ORDER BY ws_score(?, p.title, p.author) DESC LIMIT 12", (uid, q, q)))
        eps = rows(conn.execute(
            "SELECT * FROM (" + EPISODE_SQL.replace("SELECT e.id,", "SELECT ws_score(?, e.title, p.title) AS score, e.id,", 1)
            + " WHERE e.podcast_id IN (SELECT podcast_id FROM subscriptions WHERE user_id=?)) WHERE score > 0 "
            "ORDER BY score DESC, pub_date DESC LIMIT 20", (q, uid, uid)))
    for group in (tracks_, albums_, artists_, eps):
        for r in group:
            r.pop("score", None)
    return {"tracks": tracks_, "albums": albums_, "artists": artists_, "playlists": playlists_,
            "podcasts": pods, "episodes": eps}


@app.get("/api/tracks/{track_id}/stream")
async def stream_track(track_id: int, request: Request, br: int | None = None, start: float = 0,
                       user=Depends(current_user)):
    with db.session() as conn:
        t = conn.execute("SELECT path, format FROM tracks WHERE id=?", (track_id,)).fetchone()
    if not t:
        raise HTTPException(404, "Track not found")
    if not br:
        return range_file(request, t["path"], MIME.get(t["format"], "application/octet-stream"))
    if not FFMPEG:
        raise HTTPException(400, "Transcoding needs ffmpeg installed on the server")
    br = max(32, min(int(br), 320))
    args = [FFMPEG, "-v", "error", "-nostdin"]
    if start > 0:
        args += ["-ss", f"{float(start):.2f}"]
    args += ["-i", t["path"], "-map", "0:a:0", "-vn", "-c:a", "libmp3lame", "-b:a", f"{br}k", "-f", "mp3", "pipe:1"]

    async def body():
        proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL)
        try:
            while True:
                chunk = await proc.stdout.read(1 << 16)
                if not chunk:
                    break
                yield chunk
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    return StreamingResponse(body(), media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/tracks/{track_id}/played")
def played(track_id: int, user=Depends(current_user)):
    with db.session() as conn:
        conn.execute("INSERT INTO plays(user_id,track_id,played_at) VALUES(?,?,?)", (user["id"], track_id, int(time.time())))
    return {"ok": True}


@app.get("/api/history")
def history(before: int | None = None, limit: int = 100, user=Depends(current_user)):
    """Songs you played, newest first, with when. Page back with ?before=<played_at of the last one>."""
    limit = max(1, min(limit, 300))
    with db.session() as conn:
        plays = conn.execute("SELECT id, track_id, played_at FROM plays WHERE user_id=? AND played_at<? "
                             "ORDER BY played_at DESC, id DESC LIMIT ?", (user["id"], before or 2 ** 62, limit)).fetchall()
        tracks = {t["id"]: t for t in _tracks_by_ids(conn, list(dict.fromkeys(p["track_id"] for p in plays)), user["id"])}
    items = [{**tracks[p["track_id"]], "played_at": p["played_at"]} for p in plays if p["track_id"] in tracks]
    return {"items": items, "more": len(plays) == limit, "next_before": plays[-1]["played_at"] if plays else None}


# ---------------------------------------------------------------- requests (download from YouTube Music)
class RequestIn(BaseModel):
    kind: str
    source_id: str
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    year: str | None = None
    cover_url: str | None = None


def _requests_on():
    if not config.REQUESTS:
        raise HTTPException(404, "Requests are turned off on this server.")


@app.get("/api/requests/search")
def requests_search(q: str, kind: str = "album", user=Depends(current_user)):
    _requests_on()
    try:
        return {"results": music_requests.search(q, kind)}
    except Exception as exc:
        raise HTTPException(503, str(exc) or "YouTube Music isn't answering right now. Try again in a minute.")


@app.get("/api/requests")
def requests_list(user=Depends(current_user)):
    _requests_on()
    out = {"items": music_requests.listing(user), "need_approval": music_requests.needs_approval(user)}
    if user["is_admin"]:
        out["saving_to"] = music_requests.where()
    return out


@app.post("/api/requests")
def requests_create(body: RequestIn, user=Depends(current_user)):
    _requests_on()
    try:
        return music_requests.create(user, body.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _own_request(rid: int, user) -> dict:
    r = music_requests.get(rid)
    if not r or (r["user_id"] != user["id"] and not user["is_admin"]):
        raise HTTPException(404, "Request not found")
    return r


@app.get("/api/requests/suggestions")
def requests_suggestions(user=Depends(current_user)):
    _requests_on()
    return music_requests.suggestions(user)


class HideIn(BaseModel):
    source_id: str


@app.post("/api/requests/suggestions/hide")
def requests_suggestion_hide(body: HideIn, user=Depends(current_user)):
    _requests_on()
    music_requests.hide_suggestion(user, body.source_id[:80])
    return {"ok": True}


@app.post("/api/requests/{rid}/approve")
def requests_approve(rid: int, user=Depends(admin_user)):
    r = _own_request(rid, user)
    if r["status"] in ("waiting", "denied", "failed"):
        music_requests.set_status(rid, "queued")
    return music_requests.get(rid)


@app.post("/api/requests/{rid}/deny")
def requests_deny(rid: int, user=Depends(admin_user)):
    r = _own_request(rid, user)
    if r["status"] in ("waiting", "queued"):
        music_requests.set_status(rid, "denied")
    return music_requests.get(rid)


@app.post("/api/requests/{rid}/retry")
def requests_retry(rid: int, user=Depends(current_user)):
    r = _own_request(rid, user)
    if r["status"] == "failed":
        music_requests.set_status(rid, "waiting" if music_requests.needs_approval(user) else "queued")
    return music_requests.get(rid)


@app.delete("/api/requests/{rid}")
def requests_remove(rid: int, user=Depends(current_user)):
    """Takes the request off the list (downloaded songs stay in the library)."""
    _own_request(rid, user)
    music_requests.remove(rid)
    return {"ok": True}


class ListenIn(BaseModel):
    started_at: int | None = None  # when the song started (a listen is dated by its start)


@app.post("/api/tracks/{track_id}/now-playing")
def track_now_playing(track_id: int, user=Depends(current_user)):
    scrobble.now_playing(user["id"], track_id)
    return {"ok": True}


@app.post("/api/tracks/{track_id}/listen")
def track_listen(track_id: int, body: ListenIn, user=Depends(current_user)):
    now = int(time.time())
    when = body.started_at if body.started_at and now - 14 * 86400 < body.started_at <= now + 60 else now
    return {"ok": True, "queued": scrobble.enqueue(user["id"], track_id, min(when, now))}


class TokenIn(BaseModel):
    token: str


@app.get("/api/me/listenbrainz")
def listenbrainz_status(user=Depends(current_user)):
    return scrobble.status(user["id"])


@app.put("/api/me/listenbrainz")
def listenbrainz_connect(body: TokenIn, user=Depends(current_user)):
    try:
        name = scrobble.connect(user["id"], body.token)
    except scrobble.TokenError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "user": name}


@app.delete("/api/me/listenbrainz")
def listenbrainz_disconnect(user=Depends(current_user)):
    scrobble.disconnect(user["id"])
    return {"ok": True}


# Covers rarely change: keep them a day and, after that, show the kept copy at once while checking for a
# new one in the background (a changed cover shows on the next visit). Was 10 minutes, which made a
# big Albums page ask for every cover again.
COVER_CACHE = "private, max-age=86400, stale-while-revalidate=604800"


def _cover_file(path: str, size: int | None) -> FileResponse:
    if size != 0:  # s=0 asks for the original file
        thumb = images.thumbnail(path, images.pick_size(size))
        if thumb:
            return FileResponse(thumb, media_type="image/jpeg", headers={"Cache-Control": COVER_CACHE})
    return FileResponse(path, headers={"Cache-Control": COVER_CACHE})


@app.get("/api/covers/album/{album_id}")
def album_cover(album_id: int, s: int | None = None, user=Depends(current_user)):
    with db.session() as conn:
        a = conn.execute("SELECT al.title, al.cover_path, ar.name FROM albums al JOIN artists ar ON ar.id=al.artist_id "
                         "WHERE al.id=?", (album_id,)).fetchone()
    if a and a["cover_path"] and os.path.exists(a["cover_path"]):
        return _cover_file(a["cover_path"], s)
    return placeholder_svg(a["title"] if a else "?", f"album{album_id}")


@app.get("/api/covers/artist/{artist_id}")
def artist_cover(artist_id: int, s: int | None = None, user=Depends(current_user)):
    with db.session() as conn:
        a = conn.execute("SELECT name, image_path FROM artists WHERE id=?", (artist_id,)).fetchone()
        if a and a["image_path"] and os.path.exists(a["image_path"]):
            return _cover_file(a["image_path"], s)
        al = conn.execute("SELECT cover_path FROM albums WHERE artist_id=? AND cover_path IS NOT NULL "
                          "ORDER BY year DESC LIMIT 1", (artist_id,)).fetchone()
        if not al:
            al = conn.execute("SELECT al.cover_path FROM tracks t JOIN albums al ON al.id=t.album_id "
                              "WHERE t.artist_id=? AND al.cover_path IS NOT NULL LIMIT 1", (artist_id,)).fetchone()
    if al and os.path.exists(al["cover_path"]):
        return _cover_file(al["cover_path"], s)
    return placeholder_svg(a["name"] if a else "?", f"artist{artist_id}")


@app.get("/api/covers/podcast/{podcast_id}")
def podcast_cover(podcast_id: int, user=Depends(current_user)):
    with db.session() as conn:
        p = conn.execute("SELECT title, image_url FROM podcasts WHERE id=?", (podcast_id,)).fetchone()
    if p and p["image_url"]:
        return RedirectResponse(p["image_url"], headers={"Cache-Control": COVER_CACHE})
    return placeholder_svg(p["title"] if p and p["title"] else "Podcast", f"pod{podcast_id}")


@app.get("/api/covers/playlist/{playlist_id}")
def playlist_cover(playlist_id: int, s: int | None = None, user=Depends(current_user)):
    covers: list[str] = []
    with db.session() as conn:
        p = conn.execute("SELECT * FROM playlists WHERE id=? AND user_id=?", (playlist_id, user["id"])).fetchone()
        if p:
            ids = _playlist_track_ids(conn, p, user["id"])[:400]
            for i in range(0, len(ids), 200):
                chunk = ids[i:i + 200]
                got = dict(conn.execute("SELECT t.id, al.cover_path FROM tracks t JOIN albums al ON al.id=t.album_id "
                                        f"WHERE t.id IN ({','.join('?' * len(chunk))}) AND al.cover_path IS NOT NULL", chunk).fetchall())
                for tid in chunk:
                    c = got.get(tid)
                    if c and c not in covers and os.path.exists(c):
                        covers.append(c)
                if len(covers) >= 4:
                    break
    if len(covers) >= 4 and s != 0:
        tile = images.mosaic(covers, images.pick_size(s))
        if tile:
            return FileResponse(tile, media_type="image/jpeg", headers={"Cache-Control": COVER_CACHE})
    if covers:
        return _cover_file(covers[0], s)
    return placeholder_svg(p["name"] if p else "Playlist", f"pl{playlist_id}")


# ---------------------------------------------------------------- likes
@app.get("/api/likes")
def likes(user=Depends(current_user)):
    with db.session() as conn:
        return rows(conn.execute(TRACK_SQL + " WHERE l.track_id IS NOT NULL ORDER BY l.created DESC", (user["id"],)))


@app.put("/api/likes/{track_id}")
def like(track_id: int, user=Depends(current_user)):
    with db.session() as conn:
        conn.execute("INSERT OR IGNORE INTO likes(user_id,track_id,created) VALUES(?,?,?)",
                     (user["id"], track_id, int(time.time())))
    return {"liked": True}


@app.delete("/api/likes/{track_id}")
def unlike(track_id: int, user=Depends(current_user)):
    with db.session() as conn:
        conn.execute("DELETE FROM likes WHERE user_id=? AND track_id=?", (user["id"], track_id))
    return {"liked": False}


# ---------------------------------------------------------------- playlists
class PlaylistIn(BaseModel):
    name: str
    rules: dict | None = None  # set for a smart playlist


class RulesIn(BaseModel):
    rules: dict


class TrackIds(BaseModel):
    track_ids: list[int]
    allow_duplicates: bool = False


class EntryOrder(BaseModel):
    entry_ids: list[int]


class PlaylistFileIn(BaseModel):
    text: str
    name: str | None = None


def _own_playlist(conn, pid, uid):
    p = conn.execute("SELECT * FROM playlists WHERE id=? AND user_id=?", (pid, uid)).fetchone()
    if not p:
        raise HTTPException(404, "Playlist not found")
    return p


def _clean_rules(rules) -> dict:
    try:
        return smart.clean(rules)
    except smart.RuleError as exc:
        raise HTTPException(400, str(exc))


def _playlist_track_ids(conn, p, uid) -> list[int]:
    rules = smart.load(p)
    if rules:
        try:
            return smart.track_ids(conn, rules, uid)
        except smart.RuleError:
            return []
    return [r[0] for r in conn.execute("SELECT track_id FROM playlist_tracks WHERE playlist_id=? ORDER BY position", (p["id"],))]


def _tracks_by_ids(conn, ids: list[int], uid) -> list[dict]:
    """Full track rows for `ids`, in the same order (SQLite caps query parameters, so fetch in chunks)."""
    found = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for r in rows(conn.execute(TRACK_SQL + f" WHERE t.id IN ({','.join('?' * len(chunk))})", (uid, *chunk))):
            found[r["id"]] = r
    return [found[i] for i in ids if i in found]


@app.get("/api/playlists")
def playlists(user=Depends(current_user)):
    with db.session() as conn:
        out = rows(conn.execute(
            "SELECT p.id, p.name, p.updated, p.rules, COUNT(pt.id) AS track_count FROM playlists p "
            "LEFT JOIN playlist_tracks pt ON pt.playlist_id=p.id WHERE p.user_id=? GROUP BY p.id "
            "ORDER BY p.updated DESC", (user["id"],)))
        for p in out:
            p["smart"] = bool(p.pop("rules"))
            if p["smart"]:
                p["track_count"] = len(_playlist_track_ids(conn, conn.execute(
                    "SELECT * FROM playlists WHERE id=?", (p["id"],)).fetchone(), user["id"]))
        return out


@app.post("/api/playlists")
def create_playlist(body: PlaylistIn, user=Depends(current_user)):
    name = body.name.strip()[:200] or ("Smart playlist" if body.rules else "New playlist")
    rules = json.dumps(_clean_rules(body.rules)) if body.rules is not None else None
    now = int(time.time())
    with db.session() as conn:
        pid = conn.execute("INSERT INTO playlists(user_id,name,created,updated,rules) VALUES(?,?,?,?,?)",
                           (user["id"], name, now, now, rules)).lastrowid
    return {"id": pid, "name": name, "smart": bool(rules)}


@app.get("/api/smart/options")
def smart_options(user=Depends(current_user)):
    with db.session() as conn:
        genres = [r[0] for r in conn.execute(
            "SELECT g FROM (SELECT COALESCE(t.genre, al.genre) AS g, COUNT(*) AS n FROM tracks t JOIN albums al ON al.id=t.album_id "
            "GROUP BY g) WHERE g IS NOT NULL AND g<>'' ORDER BY n DESC LIMIT 40")]
    return {**smart.describe(), "genres": genres}


@app.post("/api/smart/preview")
def smart_preview(body: RulesIn, user=Depends(current_user)):
    rules = _clean_rules(body.rules)
    with db.session() as conn:
        ids = smart.track_ids(conn, rules, user["id"])
        sample = _tracks_by_ids(conn, ids[:6], user["id"])
        total = 0.0
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            total += conn.execute(f"SELECT COALESCE(SUM(duration),0) FROM tracks WHERE id IN ({','.join('?' * len(chunk))})",
                                  chunk).fetchone()[0]
    return {"count": len(ids), "duration": total, "sample": sample}


@app.get("/api/playlists/{pid}")
def get_playlist(pid: int, user=Depends(current_user)):
    with db.session() as conn:
        p = _own_playlist(conn, pid, user["id"])
        rules = smart.load(p)
        if rules:
            items = _tracks_by_ids(conn, _playlist_track_ids(conn, p, user["id"]), user["id"])
        else:
            items = rows(conn.execute(
                TRACK_SQL.replace("SELECT t.id,", "SELECT pt.id AS entry_id, t.id,") +
                " JOIN playlist_tracks pt ON pt.track_id=t.id WHERE pt.playlist_id=? ORDER BY pt.position",
                (user["id"], pid)))
    return {"id": p["id"], "name": p["name"], "updated": p["updated"], "smart": bool(rules), "rules": rules, "tracks": items}


@app.patch("/api/playlists/{pid}")
def rename_playlist(pid: int, body: PlaylistIn, user=Depends(current_user)):
    with db.session() as conn:
        _own_playlist(conn, pid, user["id"])
        conn.execute("UPDATE playlists SET name=?, updated=? WHERE id=?", (body.name.strip()[:200] or "Playlist", int(time.time()), pid))
    return {"ok": True}


@app.put("/api/playlists/{pid}/rules")
def set_playlist_rules(pid: int, body: RulesIn, user=Depends(current_user)):
    rules = _clean_rules(body.rules)
    with db.session() as conn:
        p = _own_playlist(conn, pid, user["id"])
        if not smart.load(p):
            raise HTTPException(400, "This is a regular playlist. Make a smart playlist to use rules.")
        conn.execute("UPDATE playlists SET rules=?, updated=? WHERE id=?", (json.dumps(rules), int(time.time()), pid))
    return {"ok": True}


@app.post("/api/playlists/{pid}/copy")
def copy_playlist(pid: int, user=Depends(current_user)):
    """Save what a (smart) playlist holds right now as an ordinary playlist you can edit by hand."""
    now = int(time.time())
    with db.session() as conn:
        p = _own_playlist(conn, pid, user["id"])
        ids = _playlist_track_ids(conn, p, user["id"])
        name = f"{p['name']} (copy)"
        new = conn.execute("INSERT INTO playlists(user_id,name,created,updated) VALUES(?,?,?,?)",
                           (user["id"], name, now, now)).lastrowid
        conn.executemany("INSERT INTO playlist_tracks(playlist_id,track_id,position,added_at) VALUES(?,?,?,?)",
                         [(new, tid, i, now) for i, tid in enumerate(ids)])
    return {"id": new, "name": name}


@app.delete("/api/playlists/{pid}")
def delete_playlist(pid: int, user=Depends(current_user)):
    with db.session() as conn:
        _own_playlist(conn, pid, user["id"])
        conn.execute("DELETE FROM playlists WHERE id=?", (pid,))
    return {"ok": True}


@app.post("/api/playlists/{pid}/tracks")
def add_to_playlist(pid: int, body: TrackIds, user=Depends(current_user)):
    now = int(time.time())
    with db.session() as conn:
        p = _own_playlist(conn, pid, user["id"])
        if smart.load(p):
            raise HTTPException(400, "Smart playlists fill themselves from their rules. Copy it to a regular playlist to add songs by hand.")
        wanted = list(dict.fromkeys(body.track_ids))  # same song twice in one request -> once
        known = set()
        for i in range(0, len(wanted), 500):
            chunk = wanted[i:i + 500]
            known |= {r[0] for r in conn.execute(f"SELECT id FROM tracks WHERE id IN ({','.join('?' * len(chunk))})", chunk)}
        wanted = [t for t in wanted if t in known]
        present = {r[0] for r in conn.execute("SELECT track_id FROM playlist_tracks WHERE playlist_id=?", (pid,))}
        dupes = [t for t in wanted if t in present]
        if not body.allow_duplicates:
            wanted = [t for t in wanted if t not in present]
        pos = conn.execute("SELECT COALESCE(MAX(position), -1) FROM playlist_tracks WHERE playlist_id=?", (pid,)).fetchone()[0]
        conn.executemany("INSERT INTO playlist_tracks(playlist_id,track_id,position,added_at) VALUES(?,?,?,?)",
                         [(pid, tid, pos + 1 + i, now) for i, tid in enumerate(wanted)])
        if wanted:
            conn.execute("UPDATE playlists SET updated=? WHERE id=?", (now, pid))
    return {"ok": True, "added": len(wanted), "duplicates": len(dupes), "name": p["name"]}


@app.delete("/api/playlists/{pid}/entries/{entry_id}")
def remove_from_playlist(pid: int, entry_id: int, user=Depends(current_user)):
    with db.session() as conn:
        _own_playlist(conn, pid, user["id"])
        conn.execute("DELETE FROM playlist_tracks WHERE id=? AND playlist_id=?", (entry_id, pid))
        conn.execute("UPDATE playlists SET updated=? WHERE id=?", (int(time.time()), pid))
    return {"ok": True}


@app.put("/api/playlists/{pid}/order")
def reorder_playlist(pid: int, body: EntryOrder, user=Depends(current_user)):
    with db.session() as conn:
        _own_playlist(conn, pid, user["id"])
        for i, eid in enumerate(body.entry_ids):
            conn.execute("UPDATE playlist_tracks SET position=? WHERE id=? AND playlist_id=?", (i, eid, pid))
        conn.execute("UPDATE playlists SET updated=? WHERE id=?", (int(time.time()), pid))
    return {"ok": True}


@app.get("/api/playlists/{pid}/export")
def export_playlist(pid: int, user=Depends(current_user)):
    with db.session() as conn:
        p = _own_playlist(conn, pid, user["id"])
        ids = _playlist_track_ids(conn, p, user["id"])
        tracks = []
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            got = {r["id"]: dict(r) for r in conn.execute(
                "SELECT t.id, t.path, t.title, t.duration, COALESCE(t.artist_credit, a.name) AS artist FROM tracks t "
                f"JOIN artists a ON a.id=t.artist_id WHERE t.id IN ({','.join('?' * len(chunk))})", chunk)}
            tracks += [got[t] for t in chunk if t in got]
    from urllib.parse import quote
    fname = re.sub(r'[^A-Za-z0-9 ._-]+', '', p["name"]).strip() or "playlist"
    return Response(playlist_files.export(p["name"], tracks), media_type="audio/x-mpegurl",
                    headers={"Content-Disposition": f"attachment; filename=\"{fname}.m3u8\"; filename*=UTF-8''{quote(p['name'])}.m3u8"})


@app.post("/api/playlists/import")
def import_playlist(body: PlaylistFileIn, user=Depends(current_user)):
    if len(body.text.encode("utf-8", "ignore")) > playlist_files.MAX_BYTES:
        raise HTTPException(413, "That playlist file is too big (2 MB at most).")
    name_in_file, entries = playlist_files.parse(body.text)
    if not entries:
        raise HTTPException(400, "No songs found in that file. Waveshelf reads .m3u and .m3u8 playlists.")
    now = int(time.time())
    with db.session() as conn:
        matcher = playlist_files.Matcher(conn)
        ids, missing = [], []
        for e in entries:
            tid = matcher.match(e)
            if tid:
                ids.append(tid)
            else:
                missing.append(e.get("artist_title") or os.path.basename(e["path"].replace("\\", "/")))
        if not ids:
            raise HTTPException(400, f"None of the {len(entries)} songs in that file are in your library.")
        name = (body.name or name_in_file or "Imported playlist").strip()[:200]
        pid = conn.execute("INSERT INTO playlists(user_id,name,created,updated) VALUES(?,?,?,?)",
                           (user["id"], name, now, now)).lastrowid
        conn.executemany("INSERT INTO playlist_tracks(playlist_id,track_id,position,added_at) VALUES(?,?,?,?)",
                         [(pid, tid, i, now) for i, tid in enumerate(ids)])
    return {"id": pid, "name": name, "added": len(ids), "missing": missing[:100], "missing_count": len(missing)}


# ---------------------------------------------------------------- podcasts
class FeedIn(BaseModel):
    feed_url: str  # an RSS link, Apple Podcasts link, YouTube channel/playlist link, or "apple:<id>" / "yt:<playlist>"
    directory_id: str | None = None


class Progress(BaseModel):
    position: float = 0
    completed: bool = False


@app.get("/api/podcasts")
def my_podcasts(user=Depends(current_user)):
    with db.session() as conn:
        pods = rows(conn.execute(
            "SELECT p.id, p.title, p.author, p.image_url, p.last_refresh, p.last_error, "
            "(SELECT MAX(pub_date) FROM episodes WHERE podcast_id=p.id) AS latest, "
            "(SELECT COUNT(*) FROM episodes e LEFT JOIN episode_progress ep ON ep.episode_id=e.id AND ep.user_id=s.user_id "
            " WHERE e.podcast_id=p.id AND COALESCE(ep.completed,0)=0 AND e.pub_date > s.created - 14*86400) AS unplayed "
            "FROM podcasts p JOIN subscriptions s ON s.podcast_id=p.id WHERE s.user_id=? ORDER BY latest DESC",
            (user["id"],)))
        latest = rows(conn.execute(
            EPISODE_SQL + " WHERE e.podcast_id IN (SELECT podcast_id FROM subscriptions WHERE user_id=?) "
            "ORDER BY e.pub_date DESC LIMIT 30", (user["id"], user["id"])))
        in_progress = rows(conn.execute(
            EPISODE_SQL + " WHERE ep.position > 30 AND ep.completed = 0 ORDER BY ep.updated DESC LIMIT 10", (user["id"],)))
    return {"podcasts": pods, "latest": latest, "in_progress": in_progress,
            "sources": {"apple": True, "podcastindex": podcast_sources.podcastindex_enabled(),
                        "youtube": config.YOUTUBE_PODCASTS}}


def _mark_subscribed(user_id: int, shows: list[dict]) -> list[dict]:
    with db.session() as conn:
        mine = conn.execute("SELECT p.feed_url, p.directory_id FROM podcasts p JOIN subscriptions s ON s.podcast_id=p.id "
                            "WHERE s.user_id=?", (user_id,)).fetchall()
    feeds = {r["feed_url"] for r in mine}
    dirs = {r["directory_id"] for r in mine if r["directory_id"]}
    for show in shows:
        show["subscribed"] = show.get("feed_url") in feeds or show.get("directory_id") in dirs
    return shows


@app.get("/api/podcasts/search")
def podcast_search(q: str, user=Depends(current_user)):
    try:
        return _mark_subscribed(user["id"], podcast_sources.search(q))
    except Exception as exc:
        raise HTTPException(502, f"Podcast directory search failed: {exc}")


@app.get("/api/podcasts/recommendations")
def podcast_recommendations(user=Depends(current_user)):
    """Shows like the ones you follow (worked out in the background the first time)."""
    return podcast_recs.get(user["id"])


@app.get("/api/podcasts/discover")
def podcast_discover(genre: str = "", user=Depends(current_user)):
    try:
        data = podcast_sources.discover(genre)
    except Exception as exc:
        raise HTTPException(502, f"Couldn't load podcast charts: {exc}")
    data["shows"] = _mark_subscribed(user["id"], data["shows"])
    return data


@app.post("/api/podcasts")
def subscribe(body: FeedIn, user=Depends(current_user)):
    try:
        with db.session() as conn:
            pid, created = podcasts.add(conn, body.feed_url, body.directory_id)
            conn.execute("INSERT OR IGNORE INTO subscriptions(user_id,podcast_id,created) VALUES(?,?,?)",
                         (user["id"], pid, int(time.time())))
        podcast_recs.forget(user["id"])
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Couldn't add that podcast: {exc}")
    if created:
        threading.Thread(target=podcasts.backfill_youtube, args=(pid,), daemon=True).start()
    return {"id": pid}


@app.get("/api/podcasts/{pid}")
def podcast(pid: int, user=Depends(current_user)):
    with db.session() as conn:
        p = conn.execute("SELECT p.*, (s.user_id IS NOT NULL) AS subscribed, COALESCE(s.auto_download, 0) AS auto_download "
                         "FROM podcasts p LEFT JOIN subscriptions s "
                         "ON s.podcast_id=p.id AND s.user_id=? WHERE p.id=?", (user["id"], pid)).fetchone()
        if not p:
            raise HTTPException(404, "Podcast not found")
        eps = rows(conn.execute(EPISODE_SQL + " WHERE e.podcast_id=? ORDER BY e.pub_date DESC", (user["id"], pid)))
    out = dict(p)
    out["subscribed"] = bool(out["subscribed"])
    out["auto_download"] = bool(out["auto_download"])
    out["auto_episodes"] = config.PODCAST_AUTO_EPISODES
    out["max_episodes"] = config.PODCAST_MAX_EPISODES
    return {**out, "episodes": eps}


class AutoIn(BaseModel):
    on: bool


@app.put("/api/podcasts/{pid}/auto")
def podcast_auto(pid: int, body: AutoIn, user=Depends(current_user)):
    with db.session() as conn:
        n = conn.execute("UPDATE subscriptions SET auto_download=? WHERE user_id=? AND podcast_id=?",
                         (int(body.on), user["id"], pid)).rowcount
    if not n:
        raise HTTPException(400, "Subscribe to the show first")
    if body.on:
        threading.Thread(target=podcasts.auto_manage, args=(pid,), daemon=True).start()
    return {"ok": True, "auto_download": body.on}


@app.delete("/api/podcasts/{pid}")
def unsubscribe(pid: int, user=Depends(current_user)):
    with db.session() as conn:
        conn.execute("DELETE FROM subscriptions WHERE user_id=? AND podcast_id=?", (user["id"], pid))
    podcast_recs.forget(user["id"])
    return {"ok": True}


@app.post("/api/podcasts/{pid}/refresh")
def refresh_podcast(pid: int, user=Depends(current_user)):
    try:
        with db.session() as conn:
            new = podcasts.refresh(conn, pid)
    except Exception as exc:
        raise HTTPException(502, f"Refresh failed: {exc}")
    threading.Thread(target=podcasts.auto_manage, args=(pid,), daemon=True).start()
    return {"new": new}


@app.post("/api/podcasts/refresh-all")
def refresh_all(user=Depends(current_user)):
    threading.Thread(target=podcasts.refresh_all, daemon=True).start()
    return {"ok": True}


@app.get("/api/episodes/{eid}/chapters")
def episode_chapters(eid: int, user=Depends(current_user)):
    return {"chapters": podcasts.chapters(eid)}


@app.get("/api/episodes/{eid}/stream")
async def stream_episode(eid: int, request: Request, user=Depends(current_user)):
    with db.session() as conn:
        e = conn.execute("SELECT audio_url, local_path, mime FROM episodes WHERE id=?", (eid,)).fetchone()
    if not e:
        raise HTTPException(404, "Episode not found")
    if e["local_path"] and os.path.exists(e["local_path"]):
        return range_file(request, e["local_path"], (e["mime"] or "audio/mpeg").split(";")[0])
    if e["audio_url"].startswith("ytdl:"):
        # YouTube: find the audio stream with yt-dlp, then relay it (YouTube links only work from the server).
        video_id = e["audio_url"][5:]
        for attempt in (0, 1):
            try:
                src = await asyncio.to_thread(podcast_sources.youtube_audio, video_id, attempt == 1)
            except Exception as exc:
                log.warning("YouTube audio for %s failed: %s", video_id, exc)
                raise HTTPException(502, podcast_sources.explain_youtube_error(exc))
            if src.get("duration"):
                with db.session() as conn:
                    conn.execute("UPDATE episodes SET duration=? WHERE id=? AND duration IS NULL", (src["duration"], eid))
            try:
                # YouTube slows down big requests, so ask for 10 MB at a time; players fetch the next piece themselves.
                return await _relay(src["url"], request, src.get("headers"), src.get("mime"), chunk=10 << 20)
            except UpstreamError as exc:
                if attempt == 0 and exc.status in (403, 410):
                    continue  # the saved link expired or was tied to an old address: get a fresh one
                raise HTTPException(502, f"YouTube refused the audio stream (HTTP {exc.status}).")
    if e["audio_url"].startswith("https://"):
        return RedirectResponse(e["audio_url"])
    # Plain-http feeds get proxied so HTTPS pages don't block them as mixed content.
    try:
        return await _relay(e["audio_url"], request)
    except UpstreamError as exc:
        raise HTTPException(502, f"The podcast's host answered HTTP {exc.status} for this episode.")
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Couldn't reach the podcast's host: {exc.__class__.__name__}")


class UpstreamError(Exception):
    def __init__(self, status: int):
        super().__init__(status)
        self.status = status


async def _relay(url: str, request: Request, extra_headers: dict | None = None, mime: str | None = None,
                 chunk: int | None = None):
    """Stream a remote file through the server, passing byte ranges so seeking works.
    With `chunk`, the server fetches the file from upstream in pieces of that size (YouTube slows down big
    requests) but still sends the player one continuous response."""
    client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30, read=None))
    headers = {**podcasts.UA, **(extra_headers or {})}
    first, last = 0, None
    m = re.match(r"bytes=(\d+)-(\d*)$", (request.headers.get("range") or "").strip())
    if m:
        first, last = int(m.group(1)), (int(m.group(2)) if m.group(2) else None)

    def piece_end(start):
        end = start + chunk - 1
        return end if last is None else min(end, last)

    if chunk:
        headers["Range"] = f"bytes={first}-{piece_end(first)}"
    elif request.headers.get("range"):
        headers["Range"] = request.headers["range"]
    try:
        upstream = await client.send(client.build_request("GET", url, headers=headers), stream=True)
    except Exception:
        await client.aclose()
        raise
    if upstream.status_code >= 400 and upstream.status_code != 416:
        status = upstream.status_code
        await upstream.aclose()
        await client.aclose()
        raise UpstreamError(status)
    ctype = upstream.headers.get("content-type", "")
    if mime and (not ctype or ctype.startswith(("video/", "application/octet"))):
        ctype = mime  # YouTube labels audio-only streams as video
    ctype = ctype or "audio/mpeg"

    total = None
    cr = re.match(r"bytes (\d+)-(\d+)/(\d+)", upstream.headers.get("content-range", ""))
    if chunk and upstream.status_code == 206 and cr:
        total = int(cr.group(3))
    if total is None:
        # Plain pass-through (no chunking needed, or upstream ignored the range)
        passthrough = {k: v for k, v in upstream.headers.items()
                       if k.lower() in ("content-length", "content-range", "accept-ranges")}
        passthrough.setdefault("accept-ranges", "bytes")

        async def body():
            try:
                async for piece in upstream.aiter_bytes(1 << 16):
                    yield piece
            finally:
                await upstream.aclose()
                await client.aclose()

        return StreamingResponse(body(), status_code=upstream.status_code, headers=passthrough, media_type=ctype)

    end = total - 1 if last is None else min(last, total - 1)

    async def pieces():
        resp, pos = upstream, first
        try:
            while True:
                async for data in resp.aiter_bytes(1 << 16):
                    pos += len(data)
                    yield data
                await resp.aclose()
                if pos > end:
                    return
                for attempt in range(3):
                    resp = await client.send(client.build_request(
                        "GET", url, headers={**headers, "Range": f"bytes={pos}-{piece_end(pos)}"}), stream=True)
                    if resp.status_code == 206:
                        break
                    await resp.aclose()
                    await asyncio.sleep(1 + attempt)
                else:
                    log.warning("Upstream stopped sending pieces of %s at byte %d", url[:80], pos)
                    return
        finally:
            await resp.aclose()
            await client.aclose()

    out_headers = {"accept-ranges": "bytes", "content-length": str(end - first + 1)}
    status = 200
    if request.headers.get("range"):
        status, out_headers["content-range"] = 206, f"bytes {first}-{end}/{total}"
    return StreamingResponse(pieces(), status_code=status, headers=out_headers, media_type=ctype)


@app.put("/api/episodes/{eid}/progress")
def episode_progress(eid: int, body: Progress, user=Depends(current_user)):
    with db.session() as conn:
        conn.execute("INSERT INTO episode_progress(user_id,episode_id,position,completed,updated) VALUES(?,?,?,?,?) "
                     "ON CONFLICT(user_id,episode_id) DO UPDATE SET position=excluded.position, "
                     "completed=excluded.completed, updated=excluded.updated",
                     (user["id"], eid, body.position, int(body.completed), int(time.time())))
    return {"ok": True}


@app.post("/api/episodes/{eid}/download")
def download_episode(eid: int, user=Depends(current_user)):
    podcasts.start_download(eid)
    return {"ok": True}


@app.delete("/api/episodes/{eid}/download")
def delete_episode_download(eid: int, user=Depends(current_user)):
    with db.session() as conn:
        podcasts.delete_download(conn, eid)
    return {"ok": True}


# ---------------------------------------------------------------- admin
class NewUser(BaseModel):
    username: str
    password: str
    is_admin: bool = False


class ScanIn(BaseModel):
    full: bool = False


@app.get("/api/admin/status")
def admin_status(user=Depends(admin_user)):
    with db.session() as conn:
        c = conn.execute("SELECT (SELECT COUNT(*) FROM tracks), (SELECT COUNT(*) FROM albums), "
                         "(SELECT COUNT(*) FROM artists), (SELECT COALESCE(SUM(size),0) FROM tracks), "
                         "(SELECT COALESCE(SUM(duration),0) FROM tracks), (SELECT COUNT(*) FROM podcasts), "
                         "(SELECT COUNT(*) FROM episodes WHERE local_path IS NOT NULL)").fetchone()
        last_scan = db.get_meta(conn, "last_scan")
        last_pod = db.get_meta(conn, "last_podcast_refresh")
        lv = conn.execute("SELECT SUM(lufs IS NOT NULL), SUM(loud_status='tag'), SUM(lufs IS NULL AND loud_status IS NULL) "
                          "FROM tracks").fetchone()
    return {"scan": scanner.status,
            "leveling": {"enabled": config.LEVEL_VOLUME and bool(loudness.FFMPEG), "known": lv[0] or 0,
                         "from_tags": lv[1] or 0, "pending": lv[2] or 0, "running": loudness.status["running"]}, "music_dirs": [os.path.abspath(d) for d in config.MUSIC_DIRS],
            "music_dirs_ok": [os.path.isdir(d) for d in config.MUSIC_DIRS],
            "ffmpeg": bool(FFMPEG), "last_scan": last_scan, "last_podcast_refresh": last_pod,
            "counts": {"tracks": c[0], "albums": c[1], "artists": c[2], "bytes": c[3], "seconds": c[4],
                       "podcasts": c[5], "downloaded_episodes": c[6]}}


@app.post("/api/admin/scan")
def admin_scan(body: ScanIn, user=Depends(admin_user)):
    if scanner.status["running"]:
        return {"ok": False, "detail": "A scan is already running"}
    threading.Thread(target=scanner.scan, kwargs={"full": body.full}, daemon=True).start()
    return {"ok": True}


@app.get("/api/admin/backups")
def list_backups(user=Depends(admin_user)):
    return {"backups": backup.listing(), "every_days": config.BACKUP_DAYS, "keep": config.BACKUP_KEEP,
            "folder": backup.DIR}


@app.post("/api/admin/backups")
async def backup_now(user=Depends(admin_user)):
    try:
        return await asyncio.to_thread(backup.make)
    except Exception as exc:
        raise HTTPException(500, f"Backup failed: {exc}")


async def _receive_backup(request: Request) -> str:
    """An uploaded backup file (the request body), checked and kept in the backups folder."""
    part, size = backup.upload_path(), 0
    try:
        with open(part, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > backup.MAX_UPLOAD:
                    raise backup.NotABackup("That file is too big to be a Waveshelf backup")
                f.write(chunk)
        return await asyncio.to_thread(backup.adopt, part)
    except backup.NotABackup as exc:
        if os.path.exists(part):
            os.remove(part)
        raise HTTPException(400, str(exc)) from exc


def _restore(path: str) -> dict:
    try:
        info = backup.restore(path)
    except backup.NotABackup as exc:
        raise HTTPException(400, str(exc)) from exc
    auth.forget()
    threading.Thread(target=scanner.scan, daemon=True).start()  # match the library to what's on disk now
    return info


def _setup_open():
    with db.session() as conn:
        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
            raise HTTPException(403, "This server is already set up")


@app.get("/api/setup/backups")
def setup_backups():
    """Before the first account is made: backups in the data folder, so a server that lost its database
    (e.g. a drive that didn't mount) can pick up where it left off instead of starting over."""
    _setup_open()
    out = []
    for b in backup.listing():
        try:
            out.append({**b, **backup.inspect(os.path.join(backup.DIR, b["name"]))})
        except backup.NotABackup:
            continue
    return {"backups": out}


@app.post("/api/setup/restore/{name}")
async def setup_restore(name: str):
    _setup_open()
    path = backup.path_of(name)
    if not path:
        raise HTTPException(404, "No backup with that name")
    return await asyncio.to_thread(_restore, path)


@app.post("/api/setup/restore-upload")
async def setup_restore_upload(request: Request):
    _setup_open()
    path = await _receive_backup(request)
    return await asyncio.to_thread(_restore, path)


@app.post("/api/admin/backups/{name}/restore")
async def admin_restore(name: str, user=Depends(admin_user)):
    path = backup.path_of(name)
    if not path:
        raise HTTPException(404, "No backup with that name")
    return await asyncio.to_thread(_restore, path)


@app.post("/api/admin/backups/upload")
async def admin_upload_backup(request: Request, user=Depends(admin_user)):
    """Keep a backup file from elsewhere (restore it with .../restore)."""
    path = await _receive_backup(request)
    return next(b for b in backup.listing() if b["name"] == os.path.basename(path))


@app.get("/api/admin/backups/{name}")
def download_backup(name: str, user=Depends(admin_user)):
    path = backup.path_of(name)
    if not path:
        raise HTTPException(404, "No backup with that name")
    return FileResponse(path, media_type="application/vnd.sqlite3", filename=name)


@app.get("/api/admin/users")
def admin_users(user=Depends(admin_user)):
    with db.session() as conn:
        return rows(conn.execute("SELECT id, username, is_admin, created, approved, request_auto FROM users ORDER BY approved, id"))


@app.post("/api/admin/users")
def admin_create_user(body: NewUser, user=Depends(admin_user)):
    _validate(Credentials(username=body.username, password=body.password))
    with db.session() as conn:
        if _name_taken(conn, body.username):
            raise HTTPException(400, "That username is taken")
        uid = conn.execute("INSERT INTO users(username,pw_hash,is_admin,created) VALUES(?,?,?,?)",
                           (body.username.strip(), auth.hash_password(body.password), int(body.is_admin),
                            int(time.time()))).lastrowid
    return {"id": uid}


@app.get("/api/admin/pending")
def admin_pending(user=Depends(admin_user)):
    """Accounts waiting for approval (the app checks this to tell admins about new requests)."""
    with db.session() as conn:
        return rows(conn.execute("SELECT id, username, created FROM users WHERE approved=0 ORDER BY created"))


@app.post("/api/admin/users/{uid}/approve")
def admin_approve_user(uid: int, user=Depends(admin_user)):
    with db.session() as conn:
        if not conn.execute("UPDATE users SET approved=1 WHERE id=?", (uid,)).rowcount:
            raise HTTPException(404, "No such user")
    return {"ok": True}


class UserChange(BaseModel):
    password: str | None = None
    is_admin: bool | None = None
    request_auto: bool | None = None  # their music requests download without waiting for approval


@app.patch("/api/admin/users/{uid}")
def admin_change_user(uid: int, body: UserChange, user=Depends(admin_user)):
    """Set a new password for someone who forgot theirs, make someone an admin (or not), or let their music
    requests download without approval."""
    with db.session() as conn:
        if not conn.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone():
            raise HTTPException(404, "No such user")
        if body.password is not None:
            if len(body.password) < 6:
                raise HTTPException(400, "Passwords need 6+ characters")
            conn.execute("UPDATE users SET pw_hash=? WHERE id=?", (auth.hash_password(body.password), uid))
            conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))  # signed out everywhere
        if body.is_admin is not None:
            if uid == user["id"] and not body.is_admin:
                raise HTTPException(400, "You can't remove your own admin rights")
            conn.execute("UPDATE users SET is_admin=?, approved=1 WHERE id=?", (int(body.is_admin), uid))
        if body.request_auto is not None:
            conn.execute("UPDATE users SET request_auto=? WHERE id=?", (int(body.request_auto), uid))
            if body.request_auto:  # what they already asked for goes ahead too
                conn.execute("UPDATE music_requests SET status='queued' WHERE user_id=? AND status='waiting'", (uid,))
                music_requests.start()
    auth.forget()
    return {"ok": True}


@app.delete("/api/admin/users/{uid}")
def admin_delete_user(uid: int, user=Depends(admin_user)):
    if uid == user["id"]:
        raise HTTPException(400, "You can't delete yourself")
    with db.session() as conn:
        conn.execute("DELETE FROM users WHERE id=?", (uid,))
        # tables that don't clear themselves with the account
        for table in ("request_hides", "scrobble_queue"):
            conn.execute(f"DELETE FROM {table} WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM music_requests WHERE user_id=? AND status='waiting'", (uid,))
    podcast_recs.forget(uid)
    auth.forget()
    return {"ok": True}


# ---------------------------------------------------------------- online music info (admin)
class RunIn(BaseModel):
    retry_failed: bool = False


class MatchIn(BaseModel):
    release_id: str


def _online(fn):
    try:
        return fn()
    except metadata.Offline as exc:
        raise HTTPException(502, f"The server couldn't reach the online music service: {exc}")
    except metadata.Throttled as exc:
        raise HTTPException(503, f"{exc}. Wait a minute and try again.")
    except metadata.SourceBusy as exc:
        raise HTTPException(503, f"{exc}. Try again in a few minutes.")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/admin/metadata")
def metadata_status(user=Depends(admin_user)):
    with db.session() as conn:
        return metadata.summary(conn)


# ------------------------------------------------------------------ flagged songs
class FlagIn(BaseModel):
    reason: str
    note: str | None = None


# ------------------------------------------------------------------ pick up where you left off (any device)
class QueueRef(BaseModel):
    type: str
    id: int


class PlayStateIn(BaseModel):
    device_id: str
    device: str
    items: list[QueueRef]
    idx: int
    pos: float = 0


@app.put("/api/playstate")
def save_playstate(body: PlayStateIn, user=Depends(current_user)):
    items = [{"type": i.type, "id": i.id} for i in body.items if i.type in ("track", "episode")]
    if not items:
        return {"ok": True}
    idx = max(0, min(body.idx, len(items) - 1))
    lo = max(0, idx - 100)  # keep a little history and up to 400 songs ahead
    data = {"items": items[lo:idx + 400], "idx": idx - lo, "pos": max(0.0, body.pos)}
    with db.session() as conn:
        conn.execute("INSERT OR REPLACE INTO playstate(user_id, device_id, device, data, updated) VALUES(?,?,?,?,?)",
                     (user["id"], body.device_id[:64], body.device[:60], json.dumps(data), int(time.time())))
    return {"ok": True}


@app.get("/api/playstate")
def load_playstate(user=Depends(current_user)):
    with db.session() as conn:
        row = conn.execute("SELECT * FROM playstate WHERE user_id=?", (user["id"],)).fetchone()
        if not row:
            return {"items": []}
        data = json.loads(row["data"])
        refs = data["items"]
        t_ids = [r["id"] for r in refs if r["type"] == "track"]
        e_ids = [r["id"] for r in refs if r["type"] == "episode"]
        tracks = {t["id"]: t for t in rows(conn.execute(
            TRACK_SQL + f" WHERE t.id IN ({','.join('?' * len(t_ids))})", (user["id"], *t_ids)))} if t_ids else {}
        eps = {e["id"]: e for e in rows(conn.execute(
            EPISODE_SQL + f" WHERE e.id IN ({','.join('?' * len(e_ids))})", (user["id"], *e_ids)))} if e_ids else {}
    items, idx = [], 0
    for n, r in enumerate(refs):
        found = (tracks if r["type"] == "track" else eps).get(r["id"])
        if n == data["idx"]:
            idx = len(items) if found else max(0, len(items) - 1)
        if found:
            items.append({"type": r["type"], **found})
    return {"items": items, "idx": idx, "pos": data.get("pos", 0) if refs[data["idx"]]["id"] in (tracks if refs[data["idx"]]["type"] == "track" else eps) else 0,
            "device_id": row["device_id"], "device": row["device"], "updated": row["updated"]}


# ------------------------------------------------------------------ made-for-you mixes
@app.get("/api/mixes/{key}")
def get_mix(key: str, user=Depends(current_user)):
    with db.session() as conn:
        mix = next((m for m in mixes.build(conn, user["id"]) if m["key"] == key), None)
        if not mix:
            raise HTTPException(404, "That mix isn't available today")
        found = {t["id"]: t for t in rows(conn.execute(
            TRACK_SQL + f" WHERE t.id IN ({','.join('?' * len(mix['ids']))})", (user["id"], *mix["ids"])))}
    return {**{k: v for k, v in mix.items() if k != "ids"}, "tracks": [found[i] for i in mix["ids"] if i in found]}


# ------------------------------------------------------------------ listening stats
@app.get("/api/stats")
def listening_stats(days: int = 28, tz: int = 0, user=Depends(current_user)):
    """Your listening over the last `days` days (0 = all time). tz = the browser's UTC offset in minutes
    (JavaScript's getTimezoneOffset), so hours and weekdays are your local ones.
    Two passes over the play history: plays per song (everything "top" comes from that), and plays per
    local day and hour (the clock, weekday and active-day numbers)."""
    uid = user["id"]
    since = int(time.time()) - days * 86400 if days > 0 else 0
    shift = -int(tz) * 60  # seconds to add to UTC to get local time
    with db.session() as conn:
        per_song = conn.execute(
            """WITH pc AS (SELECT track_id, COUNT(*) AS n FROM plays WHERE user_id=? AND played_at>=? GROUP BY track_id)
               SELECT pc.track_id, pc.n, t.duration, a.id AS artist_id, a.name AS artist, al.id AS album_id, al.title,
                      al.year, aa.name AS album_artist, COALESCE(NULLIF(t.genre, ''), al.genre) AS genre
               FROM pc JOIN tracks t ON t.id = pc.track_id JOIN artists a ON a.id = t.artist_id
               JOIN albums al ON al.id = t.album_id JOIN artists aa ON aa.id = al.artist_id""", (uid, since)).fetchall()
        clock = conn.execute(
            "SELECT (played_at + ?) / 86400 AS day, ((played_at + ?) % 86400) / 3600 AS hour, COUNT(*), MIN(played_at) "
            "FROM plays WHERE user_id=? AND played_at>=? GROUP BY day, hour",
            (shift, shift, uid, since)).fetchall()
        top_ids = [r["track_id"] for r in sorted(per_song, key=lambda r: (-r["n"], r["track_id"]))[:10]]
        top_tracks = rows(conn.execute(TRACK_SQL + f" WHERE t.id IN ({','.join('?' * len(top_ids))})",
                                       (uid, *top_ids))) if top_ids else []
        episodes = conn.execute("SELECT COUNT(*), COALESCE(SUM(e.duration), 0) FROM episode_progress ep JOIN episodes e "
                                "ON e.id = ep.episode_id WHERE ep.user_id=? AND ep.completed=1 AND ep.updated>=?",
                                (uid, since)).fetchone()
    plays = {r["track_id"]: r["n"] for r in per_song}
    top_tracks.sort(key=lambda t: (-plays[t["id"]], t["id"]))
    for t in top_tracks:
        t["plays"] = plays[t["id"]]

    def top(key, make, limit=10, skip=()):
        groups: dict = {}
        for r in per_song:
            k = r[key]
            if k is None or (skip and r["artist"] in skip):
                continue
            g = groups.get(k)
            if g is None:
                g = groups[k] = make(r)
            g["plays"] += r["n"]
            if "seconds" in g:
                g["seconds"] += (r["duration"] or 0) * r["n"]
        return sorted(groups.values(), key=lambda g: -g["plays"])[:limit]

    top_artists = top("artist_id", lambda r: {"id": r["artist_id"], "name": r["artist"], "plays": 0, "seconds": 0},
                      skip=("Unknown Artist", "Various Artists"))
    top_albums = top("album_id", lambda r: {"id": r["album_id"], "title": r["title"], "year": r["year"],
                                            "artist": r["album_artist"], "plays": 0})
    genres = top("genre", lambda r: {"genre": r["genre"], "plays": 0}, limit=6)
    hours, weekdays, active = [0] * 24, [0] * 7, set()  # weekdays: Sunday first
    for day, hour, n, _first in clock:
        hours[int(hour) % 24] += n
        weekdays[(int(day) + 4) % 7] += n  # 1 Jan 1970 was a Thursday
        active.add(day)
    return {"days": days, "plays": sum(plays.values()),
            "seconds": sum((r["duration"] or 0) * r["n"] for r in per_song), "songs": len(per_song),
            "artists": len({r["artist_id"] for r in per_song}), "first_play": min((c[3] for c in clock), default=None),
            "active_days": len(active), "top_tracks": top_tracks, "top_artists": top_artists,
            "top_albums": top_albums, "hours": hours, "weekdays": weekdays, "genres": genres,
            "episodes_finished": episodes[0], "episode_seconds": episodes[1]}


@app.get("/api/tracks/{track_id}/lyrics")
async def track_lyrics(track_id: int, user=Depends(current_user)):
    try:
        return await asyncio.to_thread(lyrics.get, track_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc))


@app.get("/api/tracks/{track_id}")
def one_track(track_id: int, user=Depends(current_user)):
    with db.session() as conn:
        found = rows(conn.execute(TRACK_SQL + " WHERE t.id=?", (user["id"], track_id)))
    if not found:
        raise HTTPException(404, "Song not found")
    return found[0]


@app.get("/api/tracks/{track_id}/details")
def song_details(track_id: int, user=Depends(admin_user)):
    with db.session() as conn:
        t = conn.execute("""SELECT t.id, t.path, t.title, COALESCE(t.artist_credit, a.name) AS artist, al.title AS album,
                                   aa.name AS album_artist, t.track_no, t.disc_no, t.year, t.genre, t.format, t.duration,
                                   t.tag_title, t.tag_artist, t.tag_album, t.mb_status
                            FROM tracks t JOIN artists a ON a.id=t.artist_id JOIN albums al ON al.id=t.album_id
                            JOIN artists aa ON aa.id=al.artist_id WHERE t.id=?""", (track_id,)).fetchone()
        if not t:
            raise HTTPException(404, "Song not found")
        out = dict(t)
        out["edited"] = edits.get(conn, track_id)
        out["genres"] = [r[0] for r in conn.execute(
            "SELECT genre FROM tracks WHERE genre IS NOT NULL AND genre<>'' GROUP BY genre ORDER BY COUNT(*) DESC LIMIT 40")]
    return out


class DetailsIn(BaseModel):
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    album_artist: str | None = None
    track_no: int | str | None = None
    disc_no: int | str | None = None
    year: int | str | None = None
    genre: str | None = None


@app.put("/api/tracks/{track_id}/details")
def edit_song(track_id: int, body: DetailsIn, user=Depends(admin_user)):
    try:
        return {"ok": True, "fields": edits.save(track_id, body.model_dump(exclude_unset=True), user["username"])}
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except LookupError as exc:
        raise HTTPException(404, str(exc))


@app.delete("/api/tracks/{track_id}/details")
async def reset_song(track_id: int, user=Depends(admin_user)):
    try:
        await asyncio.to_thread(edits.reset, track_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    return {"ok": True}


@app.get("/api/flags/reasons")
def flag_reasons(user=Depends(current_user)):
    return flags.REASONS


@app.get("/api/flags/mine")
def my_flags(user=Depends(current_user)):
    return flags.mine(user["id"])


@app.put("/api/tracks/{track_id}/flag")
def flag_track(track_id: int, body: FlagIn, user=Depends(current_user)):
    try:
        return flags.flag(track_id, user, body.reason, body.note)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except LookupError as exc:
        raise HTTPException(404, str(exc))


@app.delete("/api/tracks/{track_id}/flag")
def unflag_track(track_id: int, user=Depends(current_user)):
    return {"ok": flags.unflag(track_id, user["id"])}


@app.get("/api/admin/duplicates")
def admin_duplicates(user=Depends(admin_user)):
    with db.session() as conn:
        return {"enabled": config.HIDE_DUPLICATES, "duplicates": dedupe.listing(conn)}


@app.get("/api/admin/flags")
def admin_flags(user=Depends(admin_user)):
    return {"flags": flags.open_flags(), "file": config.FLAG_FILE, "reasons": flags.REASONS}


class FlagIds(BaseModel):
    ids: list[int]


@app.post("/api/admin/flags/fixed")
def flags_fixed(body: FlagIds, user=Depends(admin_user)):
    return {"closed": flags.close(body.ids, f"Marked fixed by {user['username']}")}


@app.get("/api/admin/flags/file")
def flags_file(user=Depends(admin_user)):
    return Response(flags.write_file(), media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="flagged-songs.txt"'})


# ------------------------------------------------------------------ new releases from your artists
def _releases_for(uid: int, limit: int = 200) -> list[dict]:
    with db.session() as conn:
        return rows(conn.execute(
            """SELECT r.id, r.title, r.release_type, r.release_date, r.cover_url, r.link, r.source, r.found_at,
                      a.id AS artist_id, a.name AS artist
               FROM new_releases r JOIN artists a ON a.id = r.artist_id
               WHERE r.id NOT IN (SELECT release_id FROM release_hidden WHERE user_id=?)
               ORDER BY r.release_date DESC, r.id DESC LIMIT ?""", (uid, limit)))


@app.get("/api/releases")
def new_releases(user=Depends(current_user)):
    with db.session() as conn:
        last = int(db.get_meta(conn, "last_release_check", 0))
        linked = conn.execute("SELECT COUNT(*) FROM artist_links WHERE source IS NOT NULL").fetchone()[0]
    return {"releases": _releases_for(user["id"]), "enabled": releases.enabled(), "last_check": last or None,
            "every_hours": config.NEW_RELEASES_HOURS, "days": config.NEW_RELEASE_DAYS, "artists_followed": linked,
            "status": releases.status}


@app.get("/api/releases/{rid}/tracks")
def new_release_tracks(rid: int, user=Depends(current_user)):
    with db.session() as conn:
        r = conn.execute("SELECT source, source_id FROM new_releases WHERE id=?", (rid,)).fetchone()
    if not r:
        raise HTTPException(404, "Release not found")
    return _online(lambda: releases.tracks(r["source"], r["source_id"]))


@app.post("/api/releases/{rid}/hide")
def hide_release(rid: int, user=Depends(current_user)):
    with db.session() as conn:
        conn.execute("INSERT OR IGNORE INTO release_hidden(user_id, release_id) SELECT ?, id FROM new_releases WHERE id=?",
                     (user["id"], rid))
    return {"ok": True}


@app.delete("/api/releases/hidden")
def unhide_releases(user=Depends(current_user)):
    with db.session() as conn:
        n = conn.execute("DELETE FROM release_hidden WHERE user_id=?", (user["id"],)).rowcount
    return {"ok": True, "restored": n}


@app.post("/api/releases/check")
def check_releases(user=Depends(admin_user)):
    if not releases.enabled():
        raise HTTPException(400, "New-release checks are off (NEW_RELEASES=false, or Deezer and Apple Music aren't in METADATA_SOURCES)")
    threading.Thread(target=releases.run, kwargs={"force": True}, daemon=True).start()
    return {"ok": True}


@app.post("/api/admin/metadata/run")
def metadata_run(body: RunIn, user=Depends(admin_user)):
    if not config.METADATA_LOOKUP:
        raise HTTPException(400, "Online lookup is turned off (METADATA_LOOKUP=false)")
    metadata.kick(retry_failed=body.retry_failed)
    return {"ok": True}


@app.get("/api/albums/{album_id}/candidates")
def album_candidates(album_id: int, q: str | None = None, artist: str | None = None, user=Depends(admin_user)):
    return _online(lambda: metadata.candidates(album_id, q or None, artist))


@app.post("/api/albums/{album_id}/match")
def album_match(album_id: int, body: MatchIn, user=Depends(admin_user)):
    new_id = _online(lambda: metadata.apply_manual(album_id, body.release_id.strip()))
    return {"id": new_id}


@app.post("/api/albums/{album_id}/reset")
def album_reset(album_id: int, user=Depends(admin_user)):
    metadata.reset_album(album_id)
    return {"ok": True}


@app.post("/api/albums/{album_id}/relookup")
def album_relookup(album_id: int, user=Depends(admin_user)):
    with db.session() as conn:
        conn.execute("UPDATE albums SET mb_status=NULL WHERE id=?", (album_id,))
        conn.execute("UPDATE tracks SET mb_status=NULL WHERE album_id=? AND mb_recording_id IS NULL", (album_id,))
    metadata.kick()
    return {"ok": True}


# ---------------------------------------------------------------- frontend
def _asset_version() -> str:
    h = hashlib.sha1()
    for name in ("app.js", "app.css"):
        with open(os.path.join(STATIC, name), "rb") as fh:
            h.update(fh.read())
    return h.hexdigest()[:10]


ASSET_VERSION = _asset_version()
with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as _fh:
    INDEX_HTML = (_fh.read().replace("/static/app.css", f"/static/app.css?v={ASSET_VERSION}")
                  .replace("/static/app.js", f"/static/app.js?v={ASSET_VERSION}"))

app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(os.path.join(STATIC, "manifest.webmanifest"), media_type="application/manifest+json")


_app_link: dict = {"url": None, "at": 0.0}


def _android_apk_url() -> str | None:
    """Download link of the newest Android release's APK on GitHub (looked up at most once an hour)."""
    if config.ANDROID_APP_URL:
        return config.ANDROID_APP_URL
    if _app_link["url"] and time.time() - _app_link["at"] < 3600:
        return _app_link["url"]
    try:
        ratelimit.acquire("api.github.com", max_wait=5)
        r = httpx.get(f"https://api.github.com/repos/{config.APP_REPO}/releases", params={"per_page": 20},
                      headers={"Accept": "application/vnd.github+json", "User-Agent": "Waveshelf"}, timeout=10)
        if ratelimit.is_slow_down("api.github.com", r.status_code):
            ratelimit.slowed_down("api.github.com", None, f"HTTP {r.status_code}")
        r.raise_for_status()
        for rel in r.json():
            if rel.get("draft") or rel.get("prerelease") or not str(rel.get("tag_name", "")).startswith("android-v"):
                continue
            apk = next((a["browser_download_url"] for a in rel.get("assets", []) if a.get("name", "").endswith(".apk")), None)
            if apk:
                _app_link.update(url=apk, at=time.time(), version=rel["tag_name"].removeprefix("android-v"))
                return apk
    except (httpx.HTTPError, ValueError, ratelimit.Busy) as exc:
        log.info("Couldn't look up the newest Android app: %s", exc)
    return _app_link["url"]  # last known, if any


@app.get("/api/app")
def app_info():
    """What the sign-in page offers (no sign-in needed)."""
    return {"android": config.ANDROID_APP}


@app.get("/get-app")
def get_app():
    """The sign-in page's "Get the Android app": the newest APK, or the releases page if GitHub can't be reached."""
    if not config.ANDROID_APP:
        raise HTTPException(404, "Not offered on this server")
    url = _android_apk_url() or f"https://github.com/{config.APP_REPO}/releases"
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})


@app.get("/{path:path}")
def spa(path: str):
    if path.startswith("api/"):
        raise HTTPException(404, "Not found")
    return Response(INDEX_HTML, media_type="text/html", headers={"Cache-Control": "no-cache"})


class Delivery:
    """Compress pages and JSON (not audio or images: they're already compressed and use byte ranges),
    and let browsers keep versioned app files (app.js?v=…) for a year."""

    def __init__(self, app):
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=1024, compresslevel=5)

    SECURITY = [(b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"same-origin"),
                (b"x-frame-options", b"SAMEORIGIN"), (b"permissions-policy", b"camera=(), microphone=(), geolocation=()")]

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        outer = send

        path = scope.get("path", "")
        # The app's own files: app.js/app.css are linked with ?v=<their hash>, so a copy can be kept
        # until they change; fonts and icons never change. Saves a round trip per file on every start.
        static_cache = None
        if path.startswith("/static/"):
            versioned = b"v=" in scope.get("query_string", b"")
            static_cache = b"public, max-age=31536000, immutable" if versioned or path.startswith("/static/fonts/") \
                else b"public, max-age=86400, stale-while-revalidate=604800"

        async def send(message):  # safer defaults on every response
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                have = {k.lower() for k, _ in headers}
                headers += [h for h in self.SECURITY if h[0] not in have]
                if static_cache and b"cache-control" not in have:
                    headers.append((b"cache-control", static_cache))
                message = {**message, "headers": headers}
            await outer(message)
        media = path.endswith("/stream") or path.startswith("/api/covers/") or path.startswith("/static/fonts/")
        target = self.app if media else self.gzip
        if path.startswith("/static/") and (b"v=" in scope.get("query_string", b"") or path.startswith("/static/fonts/")):
            async def send_cached(message):
                if message["type"] == "http.response.start":
                    headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"cache-control"]
                    message = {**message, "headers": headers + [(b"cache-control", b"public, max-age=31536000, immutable")]}
                await send(message)
            return await target(scope, receive, send_cached)
        return await target(scope, receive, send)


app.add_middleware(Delivery)
