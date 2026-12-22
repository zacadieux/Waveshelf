"""Podcast recommendations from the shows you follow.

Apple Podcasts has no "similar shows" list, so this works it out:
- each followed show is looked up once in the Apple directory (kept in the database) for its
  categories and its maker;
- other shows by the same maker are the strongest match ("More from …");
- Apple's top charts for the categories you follow most fill in the rest ("Because you follow …"),
  weighted by how many of your shows share the category and by chart position.
Shows you already follow never appear. Lookups are paced (the itunes host rule), so the first time
it runs in the background and the page shows it when it's ready; results are kept for 12 hours.
"""
import logging
import threading
import time
from collections import Counter

from . import config, db, podcast_sources, ratelimit

log = logging.getLogger("waveshelf.podcast_recs")

ROOT_GENRE = "26"           # Apple's "Podcasts" catch-all
KEEP = 12 * 3600
MAX_RESULTS = 24
_cache: dict[int, tuple[float, list]] = {}
_running: set[int] = set()
_lock = threading.Lock()


def init(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS podcast_apple (
        podcast_id INTEGER PRIMARY KEY, apple_id TEXT, genre_ids TEXT, genres TEXT, author TEXT, checked INTEGER NOT NULL)""")


def _lookup(title: str, author: str | None, feed_url: str) -> dict | None:
    """The Apple directory entry for a show we follow (matched by feed, else by name)."""
    data = podcast_sources._get("https://itunes.apple.com/search", {
        "media": "podcast", "term": f"{title} {author or ''}".strip()[:200], "limit": 15,
        "country": config.PODCAST_COUNTRY}).json()
    want = db.fold(title)
    best = None
    for i in data.get("results", []):
        if i.get("feedUrl") and i["feedUrl"].rstrip("/") == (feed_url or "").rstrip("/"):
            best = i
            break
        if best is None and db.fold(i.get("collectionName") or "") == want:
            best = i
    if not best:
        return None
    ids = [g for g in best.get("genreIds") or [] if g != ROOT_GENRE]
    names = [g for g in best.get("genres") or [] if g != "Podcasts"]
    return {"apple_id": str(best.get("collectionId")), "genre_ids": ids, "genres": names, "author": best.get("artistName")}


def _followed(conn, user_id: int) -> list:
    return conn.execute("SELECT p.id, p.title, p.author, p.feed_url, a.apple_id, a.genre_ids, a.author AS apple_author, a.checked "
                        "FROM subscriptions s JOIN podcasts p ON p.id=s.podcast_id LEFT JOIN podcast_apple a ON a.podcast_id=p.id "
                        "WHERE s.user_id=?", (user_id,)).fetchall()


def build(user_id: int) -> list[dict]:
    with db.session() as conn:
        shows = _followed(conn, user_id)
    # 1. Look up shows we haven't yet (YouTube channels aren't in Apple's directory).
    for s in shows:
        if s["checked"] or podcast_sources.is_youtube_feed(s["feed_url"]):
            continue
        try:
            info = _lookup(s["title"] or "", s["author"], s["feed_url"])
        except ratelimit.Busy:
            break
        except Exception as exc:
            log.info("Apple lookup for %s failed: %s", s["title"], exc)
            continue
        with db.session() as conn:
            conn.execute("INSERT OR REPLACE INTO podcast_apple VALUES(?,?,?,?,?,?)",
                         (s["id"], info and info["apple_id"], ",".join(info["genre_ids"]) if info else "",
                          ",".join(info["genres"]) if info else "", info and info["author"], int(time.time())))
    with db.session() as conn:
        shows = _followed(conn, user_id)
    if not shows:
        return []
    mine_ids = {s["apple_id"] for s in shows if s["apple_id"]}
    mine_titles = {db.fold(s["title"] or "") for s in shows}
    by_genre: dict[str, list[str]] = {}
    for s in shows:
        for g in (s["genre_ids"] or "").split(","):
            if g:
                by_genre.setdefault(g, []).append(s["title"])
    weights = Counter({g: len(t) for g, t in by_genre.items()})
    picks: dict[str, dict] = {}

    def consider(p: dict, score: float, reason: str):
        key = p.get("directory_id") or p.get("feed_url")
        if not key or key.replace("apple:", "") in mine_ids or db.fold(p.get("title") or "") in mine_titles:
            return
        cur = picks.get(key)
        if cur is None or score > cur["score"]:
            picks[key] = {**p, "score": score + (cur["score"] * 0.3 if cur else 0), "reason": reason}
        else:
            cur["score"] += score * 0.3  # recommended for two reasons: a little higher

    # 2. More from the same makers (networks often make several shows in the same vein).
    authors = Counter((s["apple_author"] or s["author"] or "").strip() for s in shows)
    for author, n in authors.most_common(6):
        if not author or len(author) < 3:
            continue
        try:
            for p in podcast_sources.apple_search(author):
                if db.fold(p.get("author") or "") == db.fold(author):
                    consider(p, 5 + n, f"More from {author}")
        except ratelimit.Busy:
            break
        except Exception as exc:
            log.info("Apple search for %s failed: %s", author, exc)
    # 3. Top charts of the categories you follow most.
    for g, w in weights.most_common(4):
        try:
            chart = podcast_sources.apple_top(g)
        except Exception:
            continue
        follow = by_genre[g][0]
        for rank, p in enumerate(chart):
            consider(p, w * 1.5 + (len(chart) - rank) / max(len(chart), 1), f"Because you follow {follow}")
    out = sorted(picks.values(), key=lambda p: -p["score"])[:MAX_RESULTS]
    for p in out:
        p.pop("score", None)
    return out


def get(user_id: int) -> dict:
    hit = _cache.get(user_id)
    fresh = hit and hit[0] > time.time() - KEEP
    if not fresh:
        with _lock:
            start = user_id not in _running
            if start:
                _running.add(user_id)
        if start:
            def run():
                try:
                    _cache[user_id] = (time.time(), build(user_id))
                except Exception:
                    log.exception("Podcast recommendations failed")
                finally:
                    _running.discard(user_id)
            threading.Thread(target=run, daemon=True, name="podcast-recs").start()
    return {"items": hit[1] if hit else [], "looking": user_id in _running}


def forget(user_id: int) -> None:
    """Following or unfollowing a show changes what to recommend."""
    _cache.pop(user_id, None)
