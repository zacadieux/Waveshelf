"""Podcast feeds: subscribe, refresh, search (iTunes directory) and downloads."""
import calendar
import html
import json
import logging
import os
import re
import threading
import time

import feedparser
import httpx

from . import config, db, podcast_sources as ps, ratelimit

log = logging.getLogger("waveshelf.podcasts")
UA = ps.UA
_refresh_lock = threading.Lock()
_downloads: set[int] = set()
_download_slots = threading.Semaphore(2)  # at most 2 episodes downloading at once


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
    host = httpx.URL(url).host
    ratelimit.acquire(host, max_wait=120)  # many shows live on the same host (Libsyn, Megaphone…): space them out
    r = httpx.get(url, headers=UA, timeout=30, follow_redirects=True)
    if ratelimit.is_slow_down(host, r.status_code):
        ratelimit.slowed_down(host, None, f"HTTP {r.status_code}")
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


def _youtube_entries(parsed) -> list[tuple]:
    """YouTube channel/playlist feed -> episode rows (Shorts skipped). Audio is fetched with yt-dlp on play."""
    out = []
    for e in parsed.entries:
        vid = e.get("yt_videoid")
        if not vid or "/shorts/" in (e.get("link") or ""):
            continue
        pub = e.get("published_parsed") or e.get("updated_parsed")
        out.append((f"yt:{vid}", e.get("title") or "Untitled video", _clean(e.get("summary")), f"ytdl:{vid}",
                    "audio/mp4", calendar.timegm(pub) if pub else None, None,
                    f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"))
    return out


def _secs(value) -> float | None:
    """'01:02:03.5', '62:03' or '3723' -> seconds."""
    try:
        return _duration(value)
    except Exception:
        return None


def _feed_chapters(e) -> tuple[str | None, str | None]:
    """Chapters an episode's feed entry gives: a link to a JSON chapters file (Podcasting 2.0), or
    the chapters themselves (Podlove Simple Chapters). -> (chapters_url, chapters JSON)."""
    url = None
    pc = e.get("podcast_chapters")
    if isinstance(pc, dict) and str(pc.get("url", "")).startswith(("http://", "https://")):
        url = pc["url"][:1000]
    listed = None
    psc = e.get("psc_chapters")
    if isinstance(psc, dict) and isinstance(psc.get("chapters"), list):
        items = [{"start": _secs(c.get("start")), "title": (c.get("title") or "").strip()[:200]}
                 for c in psc["chapters"] if isinstance(c, dict)]
        items = [c for c in items if c["start"] is not None and c["title"]]
        if items:
            listed = json.dumps(sorted(items, key=lambda c: c["start"])[:500])
    return url, listed


def _rss_entries(parsed) -> list[tuple]:
    out = []
    for e in parsed.entries:
        url, mime = _audio(e)
        if not url:
            continue
        pub = e.get("published_parsed") or e.get("updated_parsed")
        img = (e.get("image") or {}).get("href") if isinstance(e.get("image"), dict) else None
        out.append((e.get("id") or url, e.get("title") or "Untitled episode",
                    _clean(e.get("summary") or e.get("description")), url, mime,
                    calendar.timegm(pub) if pub else None, _duration(e.get("itunes_duration")), img,
                    *_feed_chapters(e)))
    return out


def _save_episodes(conn, podcast_id: int, rows: list[tuple]) -> int:
    limit = config.PODCAST_MAX_EPISODES
    if limit:  # only the newest few: older ones are never added (so they don't come back after trimming)
        rows = sorted(rows, key=lambda r: r[5] or 0, reverse=True)[:limit]
    new = 0
    for row in rows:
        guid, title, desc, url, mime, pub_ts, duration, img = row[:8]
        ch_url, ch_list = (row[8], row[9]) if len(row) > 9 else (None, None)
        values = (title, desc, url, mime, pub_ts, duration, img, ch_url, ch_list)
        cur = conn.execute("INSERT OR IGNORE INTO episodes(title,description,audio_url,mime,pub_date,duration,"
                           "image_url,chapters_url,chapters,podcast_id,guid) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           values + (podcast_id, guid))
        if cur.rowcount:
            new += 1
        else:
            # a changed chapters link means the saved list is out of date; feed-listed chapters replace it
            conn.execute("UPDATE episodes SET title=?,description=COALESCE(NULLIF(?,''),description),audio_url=?,mime=?,"
                         "pub_date=COALESCE(?,pub_date),duration=COALESCE(?,duration),image_url=?,"
                         "chapters=CASE WHEN ? IS NOT NULL THEN ? "
                         "WHEN COALESCE(chapters_url,'') != COALESCE(?,'') THEN NULL ELSE chapters END,"
                         "chapters_url=? WHERE podcast_id=? AND guid=?",
                         (title, desc, url, mime, pub_ts, duration, img, ch_list, ch_list, ch_url, ch_url, podcast_id, guid))
    trim(conn, podcast_id)
    return new


def trim(conn, podcast_id: int) -> int:
    """Keep the newest PODCAST_MAX_EPISODES episodes of a show. Also kept: episodes someone is partway
    through, and ones downloaded by hand. Removes the rest, with their downloaded files."""
    limit = config.PODCAST_MAX_EPISODES
    if not limit:
        return 0
    eps = conn.execute(
        """SELECT e.id, e.local_path, e.auto,
                  EXISTS(SELECT 1 FROM episode_progress p WHERE p.episode_id=e.id AND p.completed=0 AND p.position > 5) AS listening
           FROM episodes e WHERE e.podcast_id=? ORDER BY e.pub_date DESC, e.id DESC""", (podcast_id,)).fetchall()
    removed = 0
    for e in eps[limit:]:
        if e["listening"] or (e["local_path"] and not e["auto"]):
            continue
        if e["id"] in _downloads:
            continue  # being downloaded right now; it goes next time
        try:
            delete_download(conn, e["id"])
        except OSError:
            pass
        conn.execute("DELETE FROM episode_progress WHERE episode_id=?", (e["id"],))
        conn.execute("DELETE FROM episodes WHERE id=?", (e["id"],))
        removed += 1
    if removed:
        log.info("Podcast %s: removed %d older episodes (keeping the newest %d)", podcast_id, removed, limit)
    return removed


def trim_all() -> int:
    with db.session() as conn:
        return sum(trim(conn, r[0]) for r in conn.execute("SELECT id FROM podcasts").fetchall())


def refresh(conn, podcast_id: int, parsed=None) -> int:
    row = conn.execute("SELECT feed_url, kind FROM podcasts WHERE id=?", (podcast_id,)).fetchone()
    if not row:
        return 0
    try:
        parsed = parsed or fetch(row["feed_url"])
    except Exception as exc:
        conn.execute("UPDATE podcasts SET last_error=?, last_refresh=? WHERE id=?",
                     (str(exc), int(time.time()), podcast_id))
        raise
    feed = parsed.feed
    youtube = row["kind"] == "youtube"
    image = None
    for key in ("image", "itunes_image"):
        val = feed.get(key)
        if isinstance(val, dict) and val.get("href"):
            image = val["href"]
            break
    conn.execute("UPDATE podcasts SET title=COALESCE(?, title), author=COALESCE(?, author), "
                 "description=COALESCE(NULLIF(?, ''), description), image_url=COALESCE(?, image_url), "
                 "link=COALESCE(?, link), last_refresh=?, last_error=NULL WHERE id=?",
                 (feed.get("title"), feed.get("author") or feed.get("itunes_author"),
                  _clean(feed.get("summary") or feed.get("subtitle"), 4000), image,
                  None if youtube else feed.get("link"), int(time.time()), podcast_id))
    return _save_episodes(conn, podcast_id, _youtube_entries(parsed) if youtube else _rss_entries(parsed))


def resolve(text: str) -> dict:
    """What the user typed or picked -> {feed_url, kind, directory_id, title, image_url, link}.
    Accepts RSS feed links, Apple Podcasts links/IDs, YouTube channel/playlist links and YouTube podcasts."""
    t = text.strip()
    m = re.match(r"^apple:(\d+)$", t) or re.search(r"podcasts\.apple\.com/.*?/?id(\d{5,})", t)
    if m:
        return {"feed_url": ps.apple_feed(m.group(1)), "kind": "rss", "directory_id": f"apple:{m.group(1)}"}
    m = re.match(r"^yt:([\w-]+)$", t)
    if m:
        return {"feed_url": f"{ps.YT_FEED}?playlist_id={m.group(1)}", "kind": "youtube", "directory_id": t,
                "link": f"https://www.youtube.com/playlist?list={m.group(1)}"}
    if ps.is_youtube_feed(t):
        return {"feed_url": t, "kind": "youtube"}
    if ps.is_youtube(t):
        info = ps.youtube_resolve(t)
        return {"feed_url": info["feed_url"], "kind": "youtube", "title": info.get("title"),
                "image_url": info.get("image_url"), "link": info.get("page_url")}
    if "://" not in t:
        t = "https://" + t
    return {"feed_url": t, "kind": "rss", "directory_id": None}


def add(conn, text: str, directory_id: str | None = None) -> tuple[int, bool]:
    """Find or create the podcast. Returns (podcast id, created now)."""
    info = resolve(text)
    feed_url = info["feed_url"]
    row = conn.execute("SELECT id FROM podcasts WHERE feed_url=?", (feed_url,)).fetchone()
    if row:
        return row["id"], False
    if info["kind"] == "youtube" and not config.YOUTUBE_PODCASTS:
        raise ValueError("YouTube podcasts are turned off on this server (YOUTUBE_PODCASTS=false)")
    parsed = fetch(feed_url)  # validate before saving
    pid = conn.execute("INSERT INTO podcasts(feed_url, kind, directory_id, title, image_url, link) VALUES(?,?,?,?,?,?)",
                       (feed_url, info["kind"], directory_id or info.get("directory_id"), info.get("title"),
                        info.get("image_url"), info.get("link"))).lastrowid
    refresh(conn, pid, parsed)
    return pid, True


def backfill_youtube(podcast_id: int) -> None:
    """A YouTube feed only lists the newest 15 videos; add older long-form videos too (runs in the background)."""
    if config.PODCAST_MAX_EPISODES and config.PODCAST_MAX_EPISODES <= 15:
        return  # the feed's newest 15 already cover the episode limit
    with db.session() as conn:
        row = conn.execute("SELECT feed_url, kind FROM podcasts WHERE id=?", (podcast_id,)).fetchone()
    if not row or row["kind"] != "youtube":
        return
    videos = ps.youtube_backfill(row["feed_url"])
    rows = [(f"yt:{v['id']}", v.get("title") or "Untitled video", _clean(v.get("description")), f"ytdl:{v['id']}",
             "audio/mp4", v.get("timestamp"), v.get("duration"), f"https://i.ytimg.com/vi/{v['id']}/mqdefault.jpg")
            for v in videos]
    with db.session() as conn:
        added = _save_episodes(conn, podcast_id, rows)
    log.info("Added %d older videos to YouTube podcast %s", added, podcast_id)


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
        for pid in ids:
            try:
                auto_manage(pid)
            except Exception as exc:
                log.warning("Auto-download failed for podcast %s: %s", pid, exc)
        try:
            cleanup_downloads()
        except Exception:
            log.exception("Cleaning up podcast downloads failed")
    finally:
        _refresh_lock.release()


_EXT = {"audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a",
        "audio/aac": ".aac", "audio/ogg": ".ogg", "audio/opus": ".opus", "video/mp4": ".mp4"}


def _download(episode_id: int) -> None:
    _download_one(episode_id)


_host_locks: dict[str, threading.Lock] = {}


def _host_lock(host: str) -> threading.Lock:
    with _cache_guard:
        return _host_locks.setdefault(host, threading.Lock())


_cache_guard = threading.Lock()


def _paced_chunks(response, kbps: int):
    """Yield the body in chunks, sleeping as needed to stay under kbps (KB/s)."""
    start, done = time.monotonic(), 0
    for chunk in response.iter_bytes(1 << 16):
        yield chunk
        done += len(chunk)
        if kbps:
            ahead = done / (kbps * 1024) - (time.monotonic() - start)
            if ahead > 0:
                time.sleep(ahead)


def _download_one(episode_id: int) -> None:
    host = None
    _holding = False
    try:
        with db.session() as conn:
            ep = conn.execute("SELECT * FROM episodes WHERE id=?", (episode_id,)).fetchone()
            if not ep or ep["download_status"] != "queued" or ep["local_path"]:
                return  # cancelled while waiting (e.g. replaced by a newer episode), or already there
        youtube = ep["audio_url"].startswith("ytdl:")
        host = "www.youtube.com" if youtube else (httpx.URL(ep["audio_url"]).host or "?")
        with _host_lock(host):  # one download at a time from each host
            # Polite pace per host (see ratelimit.py); waits while the host is resting after a "slow down"
            ratelimit.acquire("download:" + host, max_wait=3600)
            _download_slots.acquire()  # at most 2 transfers at once (waiting for a host doesn't use a slot)
            _holding = True
            with db.session() as conn:
                if (conn.execute("SELECT download_status FROM episodes WHERE id=?", (episode_id,)).fetchone() or [None])[0] != "queued":
                    return  # cancelled while waiting for its turn
                conn.execute("UPDATE episodes SET download_status='downloading' WHERE id=?", (episode_id,))
            folder = os.path.join(config.PODCAST_DIR, str(ep["podcast_id"]))
            os.makedirs(folder, exist_ok=True)
            if youtube:
                path = ps.youtube_download(ep["audio_url"][5:], os.path.join(folder, str(episode_id)),
                                           kbps=config.PODCAST_DOWNLOAD_KBPS)
                mime = "audio/mp4" if path.endswith(".m4a") else "audio/webm"
                with db.session() as conn:
                    conn.execute("UPDATE episodes SET local_path=?, mime=?, download_status='done', "
                                 "chapters=CASE WHEN chapters='[]' THEN NULL ELSE chapters END WHERE id=?",
                                 (path, mime, episode_id))
                ratelimit.ok("download:" + host)
                return
            ext = _EXT.get((ep["mime"] or "").split(";")[0]) or os.path.splitext(ep["audio_url"].split("?")[0])[1] or ".mp3"
            path = os.path.join(folder, f"{episode_id}{ext}")
            tmp = path + ".part"
            with httpx.stream("GET", ep["audio_url"], headers=UA, timeout=60, follow_redirects=True) as r:
                final_host = r.url.host or host
                if ratelimit.is_slow_down(final_host, r.status_code) or ratelimit.is_slow_down(host, r.status_code):
                    rest = ratelimit.slowed_down("download:" + host, None, f"HTTP {r.status_code}")
                    raise RuntimeError(f"{host} asked to slow down (HTTP {r.status_code}); resting it for "
                                       f"{ratelimit.fmt_wait(rest)}")
                r.raise_for_status()
                with open(tmp, "wb") as fh:
                    for chunk in _paced_chunks(r, config.PODCAST_DOWNLOAD_KBPS):
                        fh.write(chunk)
            os.replace(tmp, path)
            ratelimit.ok("download:" + host)
            with db.session() as conn:
                conn.execute("UPDATE episodes SET local_path=?, download_status='done', "
                             "chapters=CASE WHEN chapters='[]' THEN NULL ELSE chapters END WHERE id=?", (path, episode_id))
    except Exception as exc:
        log.warning("Download failed for episode %s: %s", episode_id, exc)
        if "tmp" in locals() and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        with db.session() as conn:
            conn.execute("UPDATE episodes SET download_status='error' WHERE id=?", (episode_id,))
    finally:
        if _holding:
            _download_slots.release()
        _downloads.discard(episode_id)


def start_download(episode_id: int, auto: bool = False) -> None:
    """Download an episode to the server. auto=True: started by auto-download, which may replace it later;
    a download someone asks for by hand is never removed by auto-download."""
    with db.session() as conn:
        conn.execute("UPDATE episodes SET auto=?, download_status=CASE WHEN download_status='downloading' "
                     "THEN download_status ELSE 'queued' END WHERE id=?",
                     (1 if auto else 0, episode_id))
    if episode_id in _downloads:
        return
    _downloads.add(episode_id)
    threading.Thread(target=_download, args=(episode_id,), daemon=True).start()


def delete_download(conn, episode_id: int) -> None:
    row = conn.execute("SELECT local_path FROM episodes WHERE id=?", (episode_id,)).fetchone()
    if row and row["local_path"] and os.path.exists(row["local_path"]):
        os.remove(row["local_path"])
    conn.execute("UPDATE episodes SET local_path=NULL, download_status=NULL WHERE id=?", (episode_id,))


def cleanup_downloads() -> int:
    """Delete downloaded episodes nobody needs any more: finished by everyone subscribed to the show
    at least PODCAST_KEEP_DAYS ago, or from shows nobody subscribes to now. Returns how many were removed."""
    if config.PODCAST_KEEP_DAYS <= 0:
        return 0
    cutoff = int(time.time()) - int(config.PODCAST_KEEP_DAYS * 86400)
    with db.session() as conn:
        ids = [r["id"] for r in conn.execute(
            """SELECT e.id FROM episodes e
               WHERE e.local_path IS NOT NULL
               AND NOT (e.auto = 1 AND EXISTS (SELECT 1 FROM subscriptions s
                                               WHERE s.podcast_id = e.podcast_id AND s.auto_download = 1))
               AND (
                 NOT EXISTS (SELECT 1 FROM subscriptions s WHERE s.podcast_id = e.podcast_id)
                 OR (NOT EXISTS (SELECT 1 FROM subscriptions s
                                 LEFT JOIN episode_progress ep ON ep.episode_id = e.id AND ep.user_id = s.user_id
                                 WHERE s.podcast_id = e.podcast_id AND (ep.completed IS NULL OR ep.completed = 0))
                     AND (SELECT MAX(updated) FROM episode_progress WHERE episode_id = e.id) < ?))""", (cutoff,))]
        for eid in ids:
            try:
                delete_download(conn, eid)
            except OSError as exc:
                log.warning("Couldn't delete download of episode %s: %s", eid, exc)
    if ids:
        log.info("Removed %d finished podcast downloads", len(ids))
    return len(ids)


def auto_manage(podcast_id: int) -> dict:
    """Auto-download keeps up to PODCAST_AUTO_EPISODES episodes of a show on the server, like slots:
      * turning it on fills the slots with the newest episodes not played yet;
      * each newly released episode takes a slot: a played episode gives its slot up first (its download is
        deleted), otherwise the oldest one in the slots;
      * a played episode stays until a new episode comes out to replace it, and back episodes are never
        pulled in to fill a slot. Episodes downloaded by hand are never touched."""
    n = config.PODCAST_AUTO_EPISODES
    with db.session() as conn:
        users = [r[0] for r in conn.execute(
            "SELECT user_id FROM subscriptions WHERE podcast_id=? AND auto_download=1", (podcast_id,))]
        if not users:
            return {"downloading": 0, "removed": 0, "slots": []}
        marks = ",".join("?" * len(users))
        eps = [dict(r) for r in conn.execute(
            f"""SELECT e.id, e.local_path, e.download_status, e.auto,
                      (SELECT COUNT(*) FROM episode_progress p WHERE p.episode_id = e.id AND p.completed = 1
                       AND p.user_id IN ({marks})) AS played_by
               FROM episodes e WHERE e.podcast_id=? ORDER BY e.pub_date DESC, e.id DESC""", (*users, podcast_id))]
        for i, e in enumerate(eps):
            e["i"], e["played"] = i, e["played_by"] >= len(users)
        slots = [e for e in eps if e["auto"] and (e["local_path"] or e["download_status"] in ("queued", "downloading"))]
        removed = []
        if not slots:
            take = [e for e in eps[:n] if not e["played"]]
        else:
            newest_kept = min(e["i"] for e in slots)
            take = [e for e in eps[:newest_kept] if not e["played"]][:n]   # released since, newest first
        for e in reversed(take):                                         # oldest new release first
            if len(slots) >= n:
                victim = max((x for x in slots if x["played"]), key=lambda x: x["i"], default=None) \
                    or max(slots, key=lambda x: x["i"])                  # oldest played, else oldest
                slots.remove(victim)
                removed.append(victim)
            slots.append(e)
        for v in removed:
            delete_download(conn, v["id"])
            conn.execute("UPDATE episodes SET auto=0 WHERE id=?", (v["id"],))
    downloading = 0
    for e in slots:
        if not e["local_path"] and e["download_status"] not in ("downloading",) and e["id"] not in _downloads:
            start_download(e["id"], auto=True)
            downloading += 1
    if removed or downloading:
        log.info("Auto-download for podcast %s: %d downloading, %d replaced", podcast_id, downloading, len(removed))
    return {"downloading": downloading, "removed": len(removed), "slots": [e["id"] for e in slots]}


# ------------------------------------------------------------------ chapters
CHAPTERS_MAX_BYTES = 1_000_000


def _json_chapters(data) -> list[dict]:
    """Podcasting 2.0 JSON chapters -> [{start, title, url?}] (chapters marked toc:false are hidden ones)."""
    out = []
    for c in (data or {}).get("chapters") or []:
        if not isinstance(c, dict) or c.get("toc") is False:
            continue
        start, title = c.get("startTime"), str(c.get("title") or "").strip()
        if not isinstance(start, (int, float)) or not title:
            continue
        item = {"start": float(start), "title": title[:200]}
        if isinstance(c.get("url"), str) and c["url"].startswith(("http://", "https://")):
            item["url"] = c["url"][:1000]
        out.append(item)
    return sorted(out, key=lambda c: c["start"])[:500]


def _file_chapters(path: str) -> list[dict]:
    """Chapters stored inside a downloaded MP3 (ID3 CHAP frames)."""
    try:
        from mutagen.id3 import ID3
        tags = ID3(path)
    except Exception:
        return []
    out = []
    for frame in tags.getall("CHAP"):
        title = ""
        for sub in getattr(frame, "sub_frames", {}).values():
            if getattr(sub, "FrameID", "") == "TIT2" and sub.text:
                title = str(sub.text[0]).strip()
        if title:
            out.append({"start": frame.start_time / 1000.0, "title": title[:200]})
    return sorted(out, key=lambda c: c["start"])[:500]


def chapters(eid: int) -> list[dict]:
    """An episode's chapters: saved ones, else fetched from the feed's chapters link, else read from
    the downloaded file. Saved after the first look (an empty list means there are none)."""
    with db.session() as conn:
        e = conn.execute("SELECT chapters, chapters_url, local_path FROM episodes WHERE id=?", (eid,)).fetchone()
    if not e:
        return []
    if e["chapters"] is not None:
        try:
            return json.loads(e["chapters"])
        except ValueError:
            pass
    found, final = [], True
    if e["chapters_url"]:
        try:
            host = httpx.URL(e["chapters_url"]).host
            ratelimit.acquire(host, max_wait=20)
            with httpx.stream("GET", e["chapters_url"], headers=UA, timeout=20, follow_redirects=True) as r:
                r.raise_for_status()
                body = b""
                for part in r.iter_bytes():
                    body += part
                    if len(body) > CHAPTERS_MAX_BYTES:
                        raise ValueError("chapters file too big")
            found = _json_chapters(json.loads(body))
        except (httpx.HTTPError, ratelimit.Busy) as ex:
            log.info("Chapters for episode %s not reachable right now: %s", eid, ex)
            final = False  # try again next time
        except ValueError as ex:
            log.info("Chapters for episode %s unreadable: %s", eid, ex)
    if not found and e["local_path"] and os.path.exists(e["local_path"]):
        found = _file_chapters(e["local_path"])
    if final or found:
        with db.session() as conn:
            conn.execute("UPDATE episodes SET chapters=? WHERE id=?", (json.dumps(found), eid))
    return found
