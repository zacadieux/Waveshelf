"""Podcast feeds: subscribe, refresh, search (iTunes directory) and downloads."""
import calendar
import html
import logging
import os
import re
import threading
import time

import feedparser
import httpx

from . import config, db

log = logging.getLogger("waveshelf.podcasts")
UA = {"User-Agent": "Waveshelf/1.0 (self-hosted podcast player)"}
_refresh_lock = threading.Lock()
_downloads: set[int] = set()


def _clean(text: str | None, limit: int = 8000) -> str:
    if not text:
        return ""
    text = re.sub(r"<\s*(br|/p|/div|/li)\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:limit]


def _duration(value) -> float | None:
    if not value:
        return None
    try:
        parts = [float(p) for p in str(value).strip().split(":")]
    except ValueError:
        return None
    secs = 0.0
    for p in parts:
        secs = secs * 60 + p
    return secs


def fetch(url: str):
    r = httpx.get(url, headers=UA, timeout=30, follow_redirects=True)
    r.raise_for_status()
    parsed = feedparser.parse(r.content)
    if parsed.bozo and not parsed.entries and not parsed.feed.get("title"):
        raise ValueError("That URL doesn't look like a podcast RSS feed")
    return parsed


def _audio(entry):
    for enc in entry.get("enclosures", []):
        if enc.get("href") and (enc.get("type", "").startswith(("audio", "video")) or not enc.get("type")):
            return enc.get("href"), enc.get("type") or "audio/mpeg"
    for link in entry.get("links", []):
        if link.get("rel") == "enclosure" and link.get("href"):
            return link["href"], link.get("type") or "audio/mpeg"
    return None, None


def refresh(conn, podcast_id: int, parsed=None) -> int:
    row = conn.execute("SELECT feed_url FROM podcasts WHERE id=?", (podcast_id,)).fetchone()
    if not row:
        return 0
    try:
        parsed = parsed or fetch(row["feed_url"])
    except Exception as exc:
        conn.execute("UPDATE podcasts SET last_error=?, last_refresh=? WHERE id=?",
                     (str(exc), int(time.time()), podcast_id))
        raise
    feed = parsed.feed
    image = None
    for key in ("image", "itunes_image"):
        val = feed.get(key)
        if isinstance(val, dict) and val.get("href"):
            image = val["href"]
            break
    conn.execute("UPDATE podcasts SET title=?, author=?, description=?, image_url=COALESCE(?, image_url), link=?, "
                 "last_refresh=?, last_error=NULL WHERE id=?",
                 (feed.get("title") or row["feed_url"], feed.get("author") or feed.get("itunes_author"),
                  _clean(feed.get("summary") or feed.get("subtitle"), 4000), image, feed.get("link"),
                  int(time.time()), podcast_id))
    new = 0
    for e in parsed.entries:
        url, mime = _audio(e)
        if not url:
            continue
        guid = e.get("id") or url
        pub = e.get("published_parsed") or e.get("updated_parsed")
        pub_ts = calendar.timegm(pub) if pub else None
        img = (e.get("image") or {}).get("href") if isinstance(e.get("image"), dict) else None
        values = (e.get("title") or "Untitled episode", _clean(e.get("summary") or e.get("description")),
                  url, mime, pub_ts, _duration(e.get("itunes_duration")), img)
        cur = conn.execute("INSERT OR IGNORE INTO episodes(title,description,audio_url,mime,pub_date,duration,"
                           "image_url,podcast_id,guid) VALUES(?,?,?,?,?,?,?,?,?)", values + (podcast_id, guid))
        if cur.rowcount:
            new += 1
        else:
            conn.execute("UPDATE episodes SET title=?,description=?,audio_url=?,mime=?,pub_date=?,"
                         "duration=COALESCE(?,duration),image_url=? WHERE podcast_id=? AND guid=?",
                         values + (podcast_id, guid))
    return new


def add(conn, feed_url: str) -> int:
    feed_url = feed_url.strip()
    row = conn.execute("SELECT id FROM podcasts WHERE feed_url=?", (feed_url,)).fetchone()
    if row:
        return row["id"]
    parsed = fetch(feed_url)  # validate before saving
    pid = conn.execute("INSERT INTO podcasts(feed_url) VALUES(?)", (feed_url,)).lastrowid
    refresh(conn, pid, parsed)
    return pid


def refresh_all() -> None:
    if not _refresh_lock.acquire(blocking=False):
        return
    try:
        with db.session() as conn:
            ids = [r["id"] for r in conn.execute(
                "SELECT id FROM podcasts WHERE id IN (SELECT podcast_id FROM subscriptions)")]
        for pid in ids:
            try:
                with db.session() as conn:
                    refresh(conn, pid)
            except Exception as exc:
                log.warning("Refresh failed for podcast %s: %s", pid, exc)
        with db.session() as conn:
            db.set_meta(conn, "last_podcast_refresh", int(time.time()))
    finally:
        _refresh_lock.release()


def search_directory(term: str) -> list[dict]:
    r = httpx.get("https://itunes.apple.com/search", params={"media": "podcast", "term": term, "limit": 25},
                  headers=UA, timeout=20)
    r.raise_for_status()
    out = []
    for item in r.json().get("results", []):
        if item.get("feedUrl"):
            out.append({"title": item.get("collectionName"), "author": item.get("artistName"),
                        "feed_url": item["feedUrl"], "image_url": item.get("artworkUrl600") or item.get("artworkUrl100"),
                        "genre": item.get("primaryGenreName"), "episodes": item.get("trackCount")})
    return out


_EXT = {"audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a",
        "audio/aac": ".aac", "audio/ogg": ".ogg", "audio/opus": ".opus", "video/mp4": ".mp4"}


def _download(episode_id: int) -> None:
    try:
        with db.session() as conn:
            ep = conn.execute("SELECT * FROM episodes WHERE id=?", (episode_id,)).fetchone()
            conn.execute("UPDATE episodes SET download_status='downloading' WHERE id=?", (episode_id,))
        folder = os.path.join(config.PODCAST_DIR, str(ep["podcast_id"]))
        os.makedirs(folder, exist_ok=True)
        ext = _EXT.get((ep["mime"] or "").split(";")[0]) or os.path.splitext(ep["audio_url"].split("?")[0])[1] or ".mp3"
        path = os.path.join(folder, f"{episode_id}{ext}")
        tmp = path + ".part"
        with httpx.stream("GET", ep["audio_url"], headers=UA, timeout=60, follow_redirects=True) as r:
            r.raise_for_status()
            with open(tmp, "wb") as fh:
                for chunk in r.iter_bytes(1 << 16):
                    fh.write(chunk)
        os.replace(tmp, path)
        with db.session() as conn:
            conn.execute("UPDATE episodes SET local_path=?, download_status='done' WHERE id=?", (path, episode_id))
    except Exception as exc:
        log.warning("Download failed for episode %s: %s", episode_id, exc)
        with db.session() as conn:
            conn.execute("UPDATE episodes SET download_status='error' WHERE id=?", (episode_id,))
    finally:
        _downloads.discard(episode_id)


def start_download(episode_id: int) -> None:
    if episode_id in _downloads:
        return
    _downloads.add(episode_id)
    threading.Thread(target=_download, args=(episode_id,), daemon=True).start()


def delete_download(conn, episode_id: int) -> None:
    row = conn.execute("SELECT local_path FROM episodes WHERE id=?", (episode_id,)).fetchone()
    if row and row["local_path"] and os.path.exists(row["local_path"]):
        os.remove(row["local_path"])
    conn.execute("UPDATE episodes SET local_path=NULL, download_status=NULL WHERE id=?", (episode_id,))
