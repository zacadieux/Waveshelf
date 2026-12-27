"""Where podcasts come from.

* Apple Podcasts: directory search, top charts by category ("Discover"), podcasts.apple.com links.
* Podcast Index (podcastindex.org): open directory with millions of shows. Needs a free key.
* YouTube: YouTube's own podcasts (search), plus any channel or playlist followed like a podcast.
  Audio is pulled with yt-dlp.
"""
import hashlib
import html as html_lib
import logging
import os
import re
import threading
import time
from urllib.parse import parse_qs, urlparse

import httpx

from . import config, ratelimit

log = logging.getLogger("waveshelf.podcast_sources")
UA = {"User-Agent": "Waveshelf/1.2 (self-hosted podcast player; +https://github.com/zacadieux/Waveshelf)"}

APPLE_GENRES = [
    ("", "Top shows"), ("1303", "Comedy"), ("1489", "News"), ("1488", "True Crime"), ("1324", "Society & Culture"),
    ("1321", "Business"), ("1545", "Sports"), ("1487", "History"), ("1512", "Health & Fitness"),
    ("1318", "Technology"), ("1533", "Science"), ("1309", "TV & Film"), ("1310", "Music"), ("1304", "Education"),
    ("1305", "Kids & Family"), ("1301", "Arts"), ("1314", "Religion & Spirituality"), ("1502", "Leisure"),
    ("1483", "Fiction"),
]

_cache: dict[str, tuple[float, object]] = {}
_cache_lock = threading.Lock()


def _cached(key: str, ttl: float, fn):
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    value = fn()
    with _cache_lock:
        _cache[key] = (now + ttl, value)
    return value


def _get(url, params=None, headers=None, timeout=20) -> httpx.Response:
    host = httpx.URL(url).host
    ratelimit.acquire(host, max_wait=15)  # shares Apple's/YouTube's pace with the music lookups
    r = httpx.get(url, params=params, headers={**UA, **(headers or {})}, timeout=timeout, follow_redirects=True)
    if ratelimit.is_slow_down(host, r.status_code):
        ratelimit.slowed_down(host, None, f"HTTP {r.status_code}")
    else:
        ratelimit.ok(host)
    r.raise_for_status()
    return r


def _result(source, title, author, image, feed_url=None, directory_id=None, episodes=None, genre=None, description=None):
    return {"source": source, "title": title, "author": author, "image_url": image, "feed_url": feed_url,
            "directory_id": directory_id, "episodes": episodes, "genre": genre, "description": description}


# ------------------------------------------------------------------ Apple Podcasts
def apple_search(term: str) -> list[dict]:
    data = _get("https://itunes.apple.com/search", {"media": "podcast", "term": term, "limit": 25,
                                                     "country": config.PODCAST_COUNTRY}).json()
    return [_result("Apple Podcasts", i.get("collectionName"), i.get("artistName"),
                    i.get("artworkUrl600") or i.get("artworkUrl100"), i.get("feedUrl"),
                    f"apple:{i.get('collectionId')}", i.get("trackCount"), i.get("primaryGenreName"))
            for i in data.get("results", []) if i.get("feedUrl")]


def apple_feed(apple_id: str) -> str:
    data = _get("https://itunes.apple.com/lookup", {"id": apple_id, "entity": "podcast"}).json()
    for i in data.get("results", []):
        if i.get("feedUrl"):
            return i["feedUrl"]
    raise ValueError("Apple Podcasts doesn't list a public feed for that show (it may be Apple-exclusive)")


def apple_top(genre_id: str = "") -> list[dict]:
    """Apple's top podcasts chart, optionally for one category."""
    def load():
        country = config.PODCAST_COUNTRY
        url = f"https://itunes.apple.com/{country}/rss/toppodcasts/limit=60" + (f"/genre={genre_id}" if genre_id else "") + "/json"
        try:
            entries = _get(url).json().get("feed", {}).get("entry", [])
            out = []
            for e in entries:
                images = e.get("im:image") or []
                out.append(_result(
                    "Apple Podcasts", (e.get("im:name") or {}).get("label"), (e.get("im:artist") or {}).get("label"),
                    re.sub(r"/\d+x\d+bb\.", "/600x600bb.", images[-1]["label"]) if images else None,
                    None, f"apple:{e['id']['attributes']['im:id']}", None,
                    ((e.get("category") or {}).get("attributes") or {}).get("label"),
                    (e.get("summary") or {}).get("label")))
            if out:
                return out
        except Exception as exc:
            log.info("Apple chart (%s) failed: %s", url, exc)
        if genre_id:
            return []
        # Newer chart service (no categories)
        data = _get(f"https://rss.applemarketingtools.com/api/v2/{country}/podcasts/top/50/podcasts.json").json()
        return [_result("Apple Podcasts", r.get("name"), r.get("artistName"),
                        (r.get("artworkUrl100") or "").replace("100x100", "600x600") or None, None,
                        f"apple:{r.get('id')}", None, (r.get("genres") or [{}])[0].get("name"))
                for r in data.get("feed", {}).get("results", [])]
    return _cached(f"apple_top:{genre_id}:{config.PODCAST_COUNTRY}", 6 * 3600, load)


# ------------------------------------------------------------------ Podcast Index
PI = "https://api.podcastindex.org/api/1.0"


def podcastindex_enabled() -> bool:
    return bool(config.PODCASTINDEX_KEY and config.PODCASTINDEX_SECRET)


def _pi_headers():
    now = str(int(time.time()))
    auth = hashlib.sha1((config.PODCASTINDEX_KEY + config.PODCASTINDEX_SECRET + now).encode()).hexdigest()
    return {"X-Auth-Key": config.PODCASTINDEX_KEY, "X-Auth-Date": now, "Authorization": auth}


def _pi_feeds(feeds) -> list[dict]:
    out = []
    for f in feeds or []:
        if not f.get("url") or f.get("dead"):
            continue
        cats = f.get("categories") or {}
        out.append(_result("Podcast Index", f.get("title"), f.get("author") or f.get("ownerName"),
                           f.get("artwork") or f.get("image"), f.get("url"), f"pi:{f.get('id')}",
                           f.get("episodeCount"), next(iter(cats.values()), None) if isinstance(cats, dict) else None,
                           f.get("description")))
    return out


def podcastindex_search(term: str) -> list[dict]:
    if not podcastindex_enabled():
        return []
    data = _get(f"{PI}/search/byterm", {"q": term, "max": 25, "clean": ""}, _pi_headers()).json()
    return _pi_feeds(data.get("feeds"))


def podcastindex_trending(category: str = "") -> list[dict]:
    if not podcastindex_enabled():
        return []
    params = {"max": 60, "lang": "en"}
    if category:
        params["cat"] = category
    return _cached(f"pi_trending:{category}", 3 * 3600,
                   lambda: _pi_feeds(_get(f"{PI}/podcasts/trending", params, _pi_headers()).json().get("feeds")))


# ------------------------------------------------------------------ YouTube
YT_FEED = "https://www.youtube.com/feeds/videos.xml"
_YT_HOST = re.compile(r"(^|\.)(youtube\.com|youtu\.be)$")


def is_youtube(url: str) -> bool:
    try:
        return bool(_YT_HOST.search(urlparse(url if "://" in url else "https://" + url).hostname or ""))
    except ValueError:
        return False


def is_youtube_feed(url: str | None) -> bool:
    return bool(url) and url.startswith(YT_FEED)


def youtube_search(term: str) -> list[dict]:
    """YouTube's official podcasts (the "Podcasts" shelf on YouTube / YouTube Music)."""
    if not config.YOUTUBE_PODCASTS:
        return []
    try:
        from ytmusicapi import YTMusic
        results = YTMusic().search(term, filter="podcasts", limit=10)
    except Exception as exc:
        log.info("YouTube podcast search failed: %s", exc)
        return []
    out = []
    for r in results:
        bid = r.get("browseId") or ""
        playlist = bid[4:] if bid.startswith("MPSP") else r.get("playlistId")
        if not playlist:
            continue
        thumbs = r.get("thumbnails") or []
        image = max(thumbs, key=lambda t: t.get("width") or 0).get("url") if thumbs else None
        author = r.get("author") or ", ".join(a.get("name", "") for a in r.get("artists") or []) or None
        out.append(_result("YouTube", r.get("title"), author, image, f"{YT_FEED}?playlist_id={playlist}",
                           f"yt:{playlist}", None, "YouTube podcast"))
    return out


def youtube_resolve(url: str) -> dict:
    """A channel / handle / playlist link -> {feed_url, title, image_url, page_url}."""
    if "://" not in url:
        url = "https://" + url
    u = urlparse(url)
    qs = parse_qs(u.query)
    if "list" in qs:
        playlist = qs["list"][0]
        return {"feed_url": f"{YT_FEED}?playlist_id={playlist}", "page_url": f"https://www.youtube.com/playlist?list={playlist}",
                **_youtube_page_info(f"https://www.youtube.com/playlist?list={playlist}")}
    m = re.search(r"/channel/(UC[\w-]{22})", u.path)
    channel = m.group(1) if m else None
    info = {}
    if not channel:  # @handle, /c/name, /user/name or a video link: read the page to find the channel
        info = _youtube_page_info(url)
        channel = info.get("channel_id")
    if not channel:
        channel = _ytdlp_channel_id(url)
    if not channel:
        raise ValueError("Couldn't find a YouTube channel at that link")
    page = f"https://www.youtube.com/channel/{channel}"
    if not info:
        info = _youtube_page_info(page)
    return {"feed_url": f"{YT_FEED}?channel_id={channel}", "page_url": page,
            "title": info.get("title"), "image_url": info.get("image_url")}


def _youtube_page_info(url: str) -> dict:
    try:
        html = _get(url, headers={"Accept-Language": "en-US,en;q=0.8"}, timeout=15).text
    except Exception as exc:
        log.info("Couldn't read %s: %s", url, exc)
        return {}
    def meta(prop):
        m = re.search(rf'<meta (?:property|name)="{prop}" content="([^"]*)"', html)
        return m.group(1) if m else None
    cid = None
    for pattern in (r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"',
                    r'"externalId":"(UC[\w-]{22})"', r'"channelId":"(UC[\w-]{22})"'):
        m = re.search(pattern, html)
        if m:
            cid = m.group(1)
            break
    title = meta("og:title")
    return {"channel_id": cid, "title": html_lib.unescape(title) if title else None, "image_url": meta("og:image")}


_PUSHBACK = ("429", "too many requests", "not a bot", "not a robot", "sign in to confirm", "rate-limit",
             "rate limit", "http error 403", "unusual traffic")


def youtube_pushback(exc: Exception) -> float | None:
    """YouTube refused because of how much we've asked (rate limit or bot check): rest YouTube, for
    lookups and downloads alike, and say for how long. None if it was some other problem."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).lower()
    if not any(p in text for p in _PUSHBACK):
        return None
    why = "asked us to slow down or prove we're not a bot"
    rest = ratelimit.slowed_down("www.youtube.com", None, why)
    ratelimit.slowed_down("download:www.youtube.com", None, why)
    log.warning("YouTube %s; resting it for %s", why, ratelimit.fmt_wait(rest))
    return rest


class _YDL:
    """yt-dlp, paced: YouTube pushing back rests it (see youtube_pushback) and raises ratelimit.Busy,
    so callers put the work back in line instead of carrying on."""

    def __init__(self, y):
        self.y = y

    def __enter__(self):
        self.y.__enter__()
        return self

    def __exit__(self, *exc):
        return self.y.__exit__(*exc)

    def extract_info(self, *args, **kwargs):
        try:
            info = self.y.extract_info(*args, **kwargs)
        except Exception as exc:
            rest = youtube_pushback(exc)
            if rest is not None:
                raise ratelimit.Busy("www.youtube.com", rest, "resting after YouTube asked us to slow down") from exc
            raise
        ratelimit.ok("www.youtube.com")
        return info

    def prepare_filename(self, info):
        return self.y.prepare_filename(info)


def _ytdlp(opts: dict):
    import yt_dlp
    ratelimit.acquire("www.youtube.com", max_wait=60)
    base = {"quiet": True, "no_warnings": True, "noprogress": True, "socket_timeout": 30,
            "sleep_interval_requests": 1}  # yt-dlp makes several requests per video: space those out too
    if config.YOUTUBE_COOKIES and os.path.exists(config.YOUTUBE_COOKIES):
        base["cookiefile"] = config.YOUTUBE_COOKIES
    return _YDL(yt_dlp.YoutubeDL({**base, **opts}))


def explain_youtube_error(exc: Exception) -> str:
    """yt-dlp's error, in words that say what to do about it."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).replace("ERROR: ", "").strip()
    low = text.lower()
    if "confirm your age" in low or "age-restricted" in low or "age restricted" in low:
        return "This video is age-restricted. Add youtube-cookies.txt from a signed-in browser to play it."
    if "not a bot" in low or "not a robot" in low:
        return ("YouTube is asking this server to prove it isn't a bot. Export cookies from a browser signed in to "
                "YouTube as youtube-cookies.txt into Waveshelf's data folder, then try again.")
    if "private video" in low or "members-only" in low or "join this channel" in low:
        return "This video is private or for channel members only."
    if "live event" in low or "premieres in" in low or "premiere will begin" in low:
        return "This video hasn't started yet (it's a scheduled premiere or live stream)."
    if "requested format" in low or "only images are available" in low or "signature" in low or "challenge" in low:
        return ("YouTube changed something and the server's copy of yt-dlp can't read this video yet. "
                "Re-pull the Waveshelf image (it's rebuilt weekly with the newest yt-dlp).")
    if "video unavailable" in low or "not available in your country" in low or "removed" in low or "copyright" in low \
            or "terminated" in low:
        return "YouTube says this video isn't available here."
    return "YouTube wouldn't give the audio: " + text[:300]


def _ytdlp_channel_id(url: str) -> str | None:
    try:
        with _ytdlp({"extract_flat": True, "playlistend": 1}) as y:
            info = y.extract_info(url, download=False)
        cid = info.get("channel_id")
        return cid if cid and cid.startswith("UC") else None
    except Exception as exc:
        log.info("yt-dlp couldn't read %s: %s", url, exc)
        return None


def youtube_backfill(feed_url: str, limit: int = 60) -> list[dict]:
    """Older videos than the feed's newest 15: [{id, title, duration, timestamp}] (long-form videos only)."""
    qs = parse_qs(urlparse(feed_url).query)
    if "channel_id" in qs:
        url = f"https://www.youtube.com/channel/{qs['channel_id'][0]}/videos"
    elif "playlist_id" in qs:
        url = f"https://www.youtube.com/playlist?list={qs['playlist_id'][0]}"
    else:
        return []
    try:
        with _ytdlp({"extract_flat": "in_playlist", "playlistend": limit}) as y:
            info = y.extract_info(url, download=False)
    except Exception as exc:
        log.info("Couldn't list older videos for %s: %s", url, exc)
        return []
    out = []
    for e in info.get("entries") or []:
        if not e or not e.get("id") or (e.get("duration") or 999) < 90:  # skip Shorts
            continue
        out.append({"id": e["id"], "title": e.get("title"), "duration": e.get("duration"),
                    "timestamp": e.get("timestamp") or e.get("release_timestamp"), "description": e.get("description")})
    return out


_audio_cache: dict[str, tuple[float, dict]] = {}


def youtube_audio(video_id: str, fresh: bool = False) -> dict:
    """Direct audio stream for a video: {url, headers, duration}. Cached until the link expires."""
    hit = None if fresh else _audio_cache.get(video_id)
    if hit and hit[0] > time.time() + 300:
        return hit[1]
    with _ytdlp({"format": "bestaudio[ext=m4a]/bestaudio/best", "noplaylist": True}) as y:
        info = y.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
    url = info.get("url")
    if not url:
        raise ValueError("YouTube didn't offer an audio stream for this video")
    expires = int(parse_qs(urlparse(url).query).get("expire", [time.time() + 3600])[0])
    result = {"url": url, "headers": info.get("http_headers") or {}, "duration": info.get("duration"),
              "mime": "audio/mp4" if info.get("ext") == "m4a" else f"audio/{info.get('ext') or 'webm'}"}
    _audio_cache[video_id] = (expires, result)
    if len(_audio_cache) > 500:
        _audio_cache.clear()
    return result


def youtube_download(video_id: str, dest_without_ext: str, kbps: int = 0) -> str:
    """Save a video's audio as a file; returns its path. kbps caps the download speed (KB/s)."""
    opts = {"format": "bestaudio[ext=m4a]/bestaudio/best", "noplaylist": True,
            "outtmpl": dest_without_ext + ".%(ext)s", "retries": 3}
    if kbps:
        opts["ratelimit"] = kbps * 1024
    with _ytdlp(opts) as y:
        info = y.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
        return y.prepare_filename(info)


# ------------------------------------------------------------------ everything together
def _key(r: dict) -> str:
    if r.get("feed_url"):
        u = urlparse(r["feed_url"])
        return (u.hostname or "").removeprefix("www.") + u.path.rstrip("/") + ("?" + u.query if "youtube" in (u.hostname or "") else "")
    return re.sub(r"\W+", "", f"{r.get('title')}{r.get('author')}".lower())


def search(term: str) -> list[dict]:
    """Search every directory; Apple first, then Podcast Index and YouTube, without duplicates."""
    results, seen, errors = [], set(), []
    for fn in (apple_search, podcastindex_search, youtube_search):
        try:
            found = fn(term)
        except Exception as exc:
            errors.append(f"{fn.__name__}: {exc}")
            continue
        for r in found:
            k = _key(r)
            title_key = re.sub(r"\W+", "", (r.get("title") or "").lower())
            if k in seen or (r["source"] != "YouTube" and title_key and title_key in seen):
                continue
            seen.update({k, title_key})
            results.append(r)
    if not results and errors:
        raise RuntimeError("; ".join(errors))
    return results


def discover(genre_id: str = "") -> dict:
    name = dict(APPLE_GENRES).get(genre_id, "")
    shows = []
    source = "Apple Podcasts charts"
    try:
        shows = apple_top(genre_id)
    except Exception as exc:
        log.info("Apple charts unavailable: %s", exc)
    if not shows and podcastindex_enabled():
        shows = podcastindex_trending("" if not genre_id else name.split(" & ")[0])
        source = "Trending on Podcast Index"
    return {"genres": [{"id": g, "name": n} for g, n in APPLE_GENRES], "genre": genre_id, "source": source, "shows": shows}
