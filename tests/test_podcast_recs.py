"""Podcast recommendations, with a stand-in for the Apple directory."""
import time


class Resp:
    def __init__(self, data):
        self._d = data

    def json(self):
        return self._d


def show(cid, title, author, genre="Comedy"):
    return {"source": "Apple Podcasts", "title": title, "author": author, "image_url": None, "feed_url": None,
            "directory_id": f"apple:{cid}", "episodes": None, "genre": genre, "description": None}


def test_recommends_from_same_maker_and_categories(client, monkeypatch):
    from app import db, podcast_recs, podcast_sources
    with db.session() as conn:
        uid = conn.execute("SELECT id FROM users WHERE username='tester'").fetchone()[0]
        for i, (title, author) in enumerate([("Laugh Track", "Funny Network"), ("Deep Space Weekly", "Star Media")], 1):
            pid = conn.execute("INSERT INTO podcasts(feed_url,title,author) VALUES(?,?,?)", (f"https://feeds.test/{i}", title, author)).lastrowid
            conn.execute("INSERT INTO subscriptions(user_id,podcast_id,created) VALUES(?,?,?)", (uid, pid, int(time.time())))

    def fake_get(url, params=None, headers=None, timeout=20):
        term = (params or {}).get("term", "")
        if "Laugh" in term:
            return Resp({"results": [{"collectionId": 11, "collectionName": "Laugh Track", "artistName": "Funny Network",
                                      "feedUrl": "https://feeds.test/1", "genreIds": ["1303", "26"], "genres": ["Comedy", "Podcasts"]}]})
        return Resp({"results": [{"collectionId": 22, "collectionName": "Deep Space Weekly", "artistName": "Star Media",
                                  "feedUrl": "https://feeds.test/2", "genreIds": ["1533", "26"], "genres": ["Science", "Podcasts"]}]})
    monkeypatch.setattr(podcast_sources, "_get", fake_get)
    monkeypatch.setattr(podcast_sources, "apple_search", lambda term: [
        show(11, "Laugh Track", "Funny Network"), show(31, "Giggle Hour", "Funny Network"), show(32, "Other Thing", "Someone Else")]
        if term == "Funny Network" else [])
    charts = {"1303": [show(41, "Chart Comedy One", "A"), show(11, "Laugh Track", "Funny Network"), show(31, "Giggle Hour", "Funny Network")],
              "1533": [show(51, "Chart Science", "B", "Science")]}
    monkeypatch.setattr(podcast_sources, "apple_top", lambda g="": charts.get(g, []))

    recs = podcast_recs.build(uid)
    titles = [r["title"] for r in recs]
    assert titles[0] == "Giggle Hour" and recs[0]["reason"] == "More from Funny Network"  # same maker first
    assert "Laugh Track" not in titles and "Deep Space Weekly" not in titles               # never ones you follow
    assert {"Chart Comedy One", "Chart Science"} <= set(titles)
    assert "Other Thing" not in titles                                                     # a different maker
    assert next(r for r in recs if r["title"] == "Chart Science")["reason"] == "Because you follow Deep Space Weekly"
