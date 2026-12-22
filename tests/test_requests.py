"""Requests, with a stand-in for YouTube Music and yt-dlp (tests never go online)."""
import os
import subprocess
import time


class FakeYT:
    def search(self, q, filter=None, limit=20):
        if filter == "albums":
            return [{"browseId": "MPREb_testAlbum", "title": "Midnight Engines", "artists": [{"name": "Rust Valley"}], "year": "2021", "type": "Album"},
                    {"browseId": "MPREb_owned", "title": "Pine Smoke", "artists": [{"name": "Amber Hollow"}], "year": "1998"}]
        return [{"videoId": "vidSong0001", "title": "Iron Lullaby", "artists": [{"name": "Rust Valley"}], "album": {"name": "Midnight Engines", "id": "x"}, "duration_seconds": 184}]

    def get_album(self, bid):
        return {"title": "Midnight Engines", "artists": [{"name": "Rust Valley"}], "year": "2021", "thumbnails": [],
                "tracks": [{"videoId": f"vidTrack{i:04d}", "title": t, "trackNumber": i} for i, t in enumerate(["Ignition", "Last Gear"], 1)]}


def test_request_downloads_tags_and_adds_to_library(client, monkeypatch):
    from app import config, podcast_sources, ratelimit, sources

    def fake_download(video_id, base, kbps=0):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=f=500:d=3", "-c:a", "aac", base + ".m4a"], check=True)
        return base + ".m4a"
    monkeypatch.setattr(sources, "_yt", lambda: FakeYT())
    monkeypatch.setattr(podcast_sources, "youtube_download", fake_download)
    monkeypatch.setattr(ratelimit, "acquire", lambda host, max_wait=None: None)

    found = client.get("/api/requests/search", params={"q": "rust valley", "kind": "album"}).json()["results"]
    assert [r["title"] for r in found] == ["Midnight Engines", "Pine Smoke"]
    assert [r["in_library"] for r in found] == [False, True]

    r = client.post("/api/requests", json={"kind": "album", "source_id": "MPREb_testAlbum", "title": "Midnight Engines", "artist": "Rust Valley"}).json()
    assert r["status"] in ("queued", "downloading", "done")  # admin: no approval (the downloader may already have started)
    for _ in range(100):
        item = next(i for i in client.get("/api/requests").json()["items"] if i["id"] == r["id"])
        if item["status"] in ("done", "failed"):
            break
        time.sleep(0.1)
    assert item["status"] == "done", item.get("error")
    folder = os.path.join(config.REQUESTS_DIR, "Rust Valley", "Midnight Engines")
    assert sorted(os.listdir(folder)) == ["01 Ignition.m4a", "02 Last Gear.m4a"]
    import mutagen
    tags = mutagen.File(os.path.join(folder, "02 Last Gear.m4a"), easy=True)
    assert tags["album"] == ["Midnight Engines"] and tags["tracknumber"][0].startswith("2")

    assert client.post("/api/requests", json={"kind": "album", "source_id": "MPREb_testAlbum"}).status_code == 400
    assert client.post("/api/requests", json={"kind": "album", "source_id": "../../etc"}).status_code == 400
    for _ in range(100):  # the scan that follows a finished request
        if any(a["title"] == "Midnight Engines" for a in client.get("/api/albums").json()):
            break
        time.sleep(0.2)
    assert any(a["title"] == "Midnight Engines" for a in client.get("/api/albums").json())


def test_safe_file_names():
    from app.music_requests import safe_name
    assert safe_name('AC/DC: "Live"?', "x") == "AC DC Live"
    assert safe_name("...", "fallback") == "fallback"
