"""Podcast chapters: listed in the feed, linked as a JSON file, or stored inside the MP3."""
import json
import subprocess

import feedparser

from app import db, podcasts

FEED = """<?xml version="1.0"?><rss version="2.0" xmlns:podcast="https://podcastindex.org/namespace/1.0"
 xmlns:psc="http://podlove.org/simple-chapters"><channel><title>Show</title>
<item><title>Listed</title><guid>g-listed</guid><enclosure url="http://x.test/a.mp3" type="audio/mpeg"/>
 <psc:chapters version="1.2"><psc:chapter start="00:05:30" title="Main topic"/><psc:chapter start="00:00:00" title="Intro"/></psc:chapters></item>
<item><title>Linked</title><guid>g-linked</guid><enclosure url="http://x.test/b.mp3" type="audio/mpeg"/>
 <podcast:chapters url="https://x.test/b.json" type="application/json+chapters"/></item>
<item><title>Plain</title><guid>g-plain</guid><enclosure url="http://x.test/c.mp3" type="audio/mpeg"/></item>
</channel></rss>"""


class _Stream:
    def __init__(self, body): self.body = body
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def raise_for_status(self): pass
    def iter_bytes(self): yield self.body


def _show(conn):
    conn.execute("INSERT OR IGNORE INTO podcasts(id,feed_url,title,last_refresh) VALUES(77,'http://x.test/feed','Show',1)")
    podcasts._save_episodes(conn, 77, podcasts._rss_entries(feedparser.parse(FEED)))
    return {r["guid"]: r["id"] for r in conn.execute("SELECT id, guid FROM episodes WHERE podcast_id=77")}


def test_chapters_from_feed_link_and_file(client, monkeypatch, tmp_path):
    with db.session() as conn:
        ids = _show(conn)
    assert [c["title"] for c in podcasts.chapters(ids["g-listed"])] == ["Intro", "Main topic"]
    assert podcasts.chapters(ids["g-listed"])[1]["start"] == 330

    body = json.dumps({"version": "1.2.0", "chapters": [
        {"startTime": 0, "title": "Cold open"}, {"startTime": 61.5, "title": "News", "url": "https://news.test"},
        {"startTime": 90, "title": "Hidden", "toc": False}]}).encode()
    calls = []
    monkeypatch.setattr(podcasts.httpx, "stream", lambda *a, **k: calls.append(a) or _Stream(body))
    got = client.get(f"/api/episodes/{ids['g-linked']}/chapters").json()["chapters"]
    assert [c["title"] for c in got] == ["Cold open", "News"] and got[1]["url"] == "https://news.test"
    client.get(f"/api/episodes/{ids['g-linked']}/chapters")
    assert len(calls) == 1  # saved after the first look

    # an MP3 with ID3 chapters, as if downloaded
    mp3 = tmp_path / "c.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", "3", str(mp3)], check=True)
    from mutagen.id3 import CHAP, ID3, TIT2
    tags = ID3()
    tags.add(CHAP(element_id="c0", start_time=0, end_time=1500, sub_frames=[TIT2(text=["Part one"])]))
    tags.add(CHAP(element_id="c1", start_time=1500, end_time=3000, sub_frames=[TIT2(text=["Part two"])]))
    tags.save(str(mp3))
    with db.session() as conn:
        conn.execute("UPDATE episodes SET local_path=? WHERE id=?", (str(mp3), ids["g-plain"]))
    assert [(c["start"], c["title"]) for c in podcasts.chapters(ids["g-plain"])] == [(0.0, "Part one"), (1.5, "Part two")]

    # a refresh that drops the feed's chapter link clears the saved list
    with db.session() as conn:
        assert conn.execute("SELECT chapters FROM episodes WHERE id=?", (ids["g-linked"],)).fetchone()[0]
        podcasts._save_episodes(conn, 77, [r[:8] + (None, None) for r in podcasts._rss_entries(feedparser.parse(FEED))])
        assert conn.execute("SELECT chapters FROM episodes WHERE id=?", (ids["g-linked"],)).fetchone()[0] is None
