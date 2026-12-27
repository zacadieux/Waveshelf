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
    folder = os.path.join(config.MUSIC_DIRS[0], "Rust Valley", "Midnight Engines")  # filed in the music folder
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


def _fake(monkeypatch):
    from app import podcast_sources, ratelimit, sources

    def fake_download(video_id, base, kbps=0):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=f=600:d=2", "-c:a", "aac", base + ".m4a"], check=True)
        return base + ".m4a"
    monkeypatch.setattr(sources, "_yt", lambda: FakeYT())
    monkeypatch.setattr(podcast_sources, "youtube_download", fake_download)
    monkeypatch.setattr(ratelimit, "acquire", lambda host, max_wait=None: None)


def test_joins_existing_folders_and_skips_songs_already_there(client, monkeypatch):
    from app import config, music_requests
    _fake(monkeypatch)
    music = config.MUSIC_DIRS[0]
    # "AMBER HOLLOW" / "pine smoke (1998)" must land in the existing "Amber Hollow/Pine Smoke" folder.
    folder = music_requests.album_folder("AMBER HOLLOW", "pine smoke (1998)")
    assert folder == os.path.join(music, "Amber Hollow", "Pine Smoke")
    before = sorted(os.listdir(folder))
    path = music_requests._download_track("vidX0000001", folder, "Cedar Line", "Amber Hollow", "Pine Smoke", "Amber Hollow", 1, "1998")
    assert os.path.basename(path) == "01 Cedar Line.mp3"  # already had it: nothing downloaded
    path = music_requests._download_track("vidX0000002", folder, "New Song", "Amber Hollow", "Pine Smoke", "Amber Hollow", 3, "1998")
    assert sorted(os.listdir(folder)) == sorted(before + ["03 New Song.m4a"])
    assert music_requests._library_artist("AMBER HOLLOW") == "Amber Hollow"


def test_read_only_music_folder_falls_back_then_moves_in(client, monkeypatch):
    from app import config, music_requests
    _fake(monkeypatch)
    monkeypatch.setattr(music_requests, "_writable", lambda folder: False)
    assert music_requests.where() == {"folder": config.REQUESTS_FALLBACK_DIR, "in_library": False}
    folder = music_requests.album_folder("Gale Harbor", "Lighthouse")
    assert folder.startswith(config.REQUESTS_FALLBACK_DIR)
    music_requests._download_track("vidX0000003", folder, "Beacon", "Gale Harbor", "Lighthouse", "Gale Harbor", 1, "1989")
    monkeypatch.setattr(music_requests, "_writable", lambda folder: True)  # the volume made writable
    assert music_requests.move_earlier_downloads() == 1
    assert os.path.exists(os.path.join(config.MUSIC_DIRS[0], "Gale Harbor", "Lighthouse", "01 Beacon.m4a"))
    assert not os.path.exists(folder)


def test_admin_can_let_someone_request_without_approval(client, monkeypatch):
    from fastapi.testclient import TestClient

    from app import music_requests
    from app.main import app
    monkeypatch.setattr(music_requests, "start", lambda: None)  # keep requests where they are
    client.post("/api/admin/users", json={"username": "trusted", "password": "trust1234"})
    them = TestClient(app)
    them.post("/api/login", json={"username": "trusted", "password": "trust1234"})
    uid = them.get("/api/me").json()["id"]
    first = them.post("/api/requests", json={"kind": "song", "source_id": "vidWaiting01", "title": "A"}).json()
    assert first["status"] == "waiting" and them.get("/api/requests").json()["need_approval"]
    assert them.patch(f"/api/admin/users/{uid}", json={"request_auto": True}).status_code == 403  # not their call
    assert client.patch(f"/api/admin/users/{uid}", json={"request_auto": True}).status_code == 200
    assert next(u for u in client.get("/api/admin/users").json() if u["id"] == uid)["request_auto"]
    assert music_requests.get(first["id"])["status"] == "queued"           # what was waiting goes ahead
    second = them.post("/api/requests", json={"kind": "song", "source_id": "vidStraight1", "title": "B"}).json()
    assert second["status"] == "queued" and not them.get("/api/requests").json()["need_approval"]
    assert them.get("/api/me").json()["request_auto"]
    client.patch(f"/api/admin/users/{uid}", json={"request_auto": False})
    third = them.post("/api/requests", json={"kind": "song", "source_id": "vidWaitAgn1", "title": "C"}).json()
    assert third["status"] == "waiting"
