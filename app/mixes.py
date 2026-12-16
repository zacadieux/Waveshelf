"""'Made for you' mixes, rebuilt every day from each person's own listening (nothing leaves the server).

  Daily Mix 1-3  one of your most-played artists (last 90 days) plus artists that share its genres,
                 favouring songs you play and like, with no artist twice in a row where possible
  Rediscover     songs you played a lot (or liked) but haven't heard for two months
  Fresh finds    songs added in the last two months that you haven't played yet

A mix stays the same all day (seeded by person + date), so it doesn't reshuffle every time Home loads.
"""
import random
import time
from datetime import date



MIX_LEN = 30
MIN_LEN = 8
_cache: dict[tuple, list] = {}


def _spread(rng: random.Random, tracks: list[dict]) -> list[dict]:
    """Shuffle, then avoid the same artist twice in a row where possible."""
    rng.shuffle(tracks)
    out = []
    pool = tracks[:]
    while pool:
        last = out[-1]["artist_id"] if out else None
        pick = next((t for t in pool if t["artist_id"] != last), pool[0])
        pool.remove(pick)
        out.append(pick)
    return out


def _weighted(rng: random.Random, tracks: list[dict], n: int) -> list[dict]:
    """n tracks, favouring ones played often or liked (but every track has a chance)."""
    keyed = sorted(tracks, key=lambda t: rng.random() ** (1.0 / (1 + t["plays"] + 3 * t["liked"])), reverse=True)
    return keyed[:n]


def build(conn, uid: int) -> list[dict]:
    key = (uid, date.today().isoformat())
    if key in _cache:
        return _cache[key]
    rng = random.Random(f"{uid}-{key[1]}")
    now = int(time.time())
    tracks = {r["id"]: dict(r) for r in conn.execute(
        """SELECT t.id, t.artist_id, t.album_id, t.added_at, COALESCE(NULLIF(t.genre, ''), al.genre) AS genre,
                  a.name AS artist, COALESCE(p.n, 0) AS plays, p.last AS last_played, (l.track_id IS NOT NULL) AS liked
           FROM tracks t JOIN albums al ON al.id=t.album_id JOIN artists a ON a.id=t.artist_id
           LEFT JOIN (SELECT track_id, COUNT(*) n, MAX(played_at) last FROM plays WHERE user_id=? GROUP BY track_id) p
                  ON p.track_id = t.id
           LEFT JOIN likes l ON l.track_id = t.id AND l.user_id = ?""", (uid, uid))}
    real = lambda t: t["artist"] not in ("Unknown Artist", "Various Artists")
    mixes = []

    # Daily mixes around your top artists (recent first, then all-time, then the biggest artists you have)
    seeds = [r[0] for r in conn.execute(
        """SELECT t.artist_id FROM plays p JOIN tracks t ON t.id=p.track_id JOIN artists a ON a.id=t.artist_id
           WHERE p.user_id=? AND p.played_at>? AND a.name NOT IN ('Unknown Artist','Various Artists')
           GROUP BY t.artist_id ORDER BY COUNT(*) DESC LIMIT 8""", (uid, now - 90 * 86400))]
    if len(seeds) < 3:
        seeds += [r[0] for r in conn.execute(
            """SELECT t.artist_id FROM tracks t JOIN artists a ON a.id=t.artist_id
               WHERE a.name NOT IN ('Unknown Artist','Various Artists') GROUP BY t.artist_id
               ORDER BY COUNT(*) DESC LIMIT 8""") if r[0] not in seeds]
    used_genre_sets = []
    for seed in seeds:
        if len([m for m in mixes if m["key"].startswith("daily")]) >= 3:
            break
        own = [t for t in tracks.values() if t["artist_id"] == seed]
        genres = {t["genre"] for t in own if t["genre"]}
        if genres and genres in used_genre_sets and len(seeds) > 3:
            continue  # same sound as a mix we already have: try the next artist
        used_genre_sets.append(genres)
        similar = [t for t in tracks.values() if t["artist_id"] != seed and real(t) and t["genre"] and t["genre"] in genres]
        if len(similar) < MIX_LEN // 2:  # few genre matches: add songs by your other favourite artists
            have = {t["id"] for t in similar}
            seed_set = set(seeds)
            similar += [t for t in tracks.values() if t["artist_id"] in seed_set and t["artist_id"] != seed and t["id"] not in have]
        picked = _weighted(rng, own, min(len(own), 10)) + _weighted(rng, similar, MIX_LEN - min(len(own), 10))
        if len(picked) < MIN_LEN:
            continue
        picked = _spread(rng, picked)
        names = [own[0]["artist"]] if own else []
        for t in picked:
            if t["artist"] not in names and real(t):
                names.append(t["artist"])
        n = len([m for m in mixes if m["key"].startswith("daily")]) + 1
        mixes.append({"key": f"daily{n}", "title": f"Daily Mix {n}",
                      "subtitle": ", ".join(names[:3]) + (" and more" if len(names) > 3 else ""),
                      "ids": [t["id"] for t in picked]})

    # Rediscover: once-favourites you haven't heard lately
    old = [t for t in tracks.values() if (t["plays"] >= 3 or t["liked"]) and (t["last_played"] or 0) < now - 60 * 86400]
    if len(old) >= MIN_LEN:
        pick = _spread(rng, _weighted(rng, old, MIX_LEN))
        mixes.append({"key": "rediscover", "title": "Rediscover", "subtitle": "Songs you loved but haven't played in a while",
                      "ids": [t["id"] for t in pick]})

    # Fresh finds: new to the library and not played yet (or, failing that, never played at all)
    fresh = [t for t in tracks.values() if not t["plays"] and (t["added_at"] or 0) > now - 60 * 86400]
    title, sub = "Fresh finds", "New in your library and not played yet"
    if len(fresh) < MIN_LEN:
        fresh = [t for t in tracks.values() if not t["plays"]]
        title, sub = "Unplayed", "Songs in your library you haven't played yet"
    if len(fresh) >= MIN_LEN:
        mixes.append({"key": "fresh", "title": title, "subtitle": sub,
                      "ids": [t["id"] for t in _spread(rng, rng.sample(fresh, min(MIX_LEN, len(fresh))))]})

    for m in mixes:  # four different album covers for the mosaic
        covers = []
        for i in m["ids"]:
            a = tracks[i]["album_id"]
            if a not in covers:
                covers.append(a)
            if len(covers) == 4:
                break
        m["covers"] = covers
        m["count"] = len(m["ids"])
    if len(_cache) > 200:
        _cache.clear()
    _cache[key] = mixes
    return mixes


def forget(uid: int | None = None):
    """Drop cached mixes (after a library scan, so removed songs don't linger)."""
    if uid is None:
        _cache.clear()
    else:
        for k in [k for k in _cache if k[0] == uid]:
            _cache.pop(k, None)
