def _new(client, name, **extra):
    return client.post("/api/playlists", json={"name": name, **extra})


def test_duplicates_are_skipped_unless_asked(client, tracks):
    pid = _new(client, "Road Trip").json()["id"]
    ids = [t["id"] for t in tracks[:3]]
    assert client.post(f"/api/playlists/{pid}/tracks", json={"track_ids": ids + [999999]}).json()["added"] == 3
    r = client.post(f"/api/playlists/{pid}/tracks", json={"track_ids": ids[:2]}).json()
    assert (r["added"], r["duplicates"]) == (0, 2)
    r = client.post(f"/api/playlists/{pid}/tracks", json={"track_ids": ids[:1], "allow_duplicates": True}).json()
    assert r["added"] == 1
    assert len(client.get(f"/api/playlists/{pid}").json()["tracks"]) == 4


def test_export_then_import_from_another_computer(client, tracks):
    pid = _new(client, "Export me").json()["id"]
    client.post(f"/api/playlists/{pid}/tracks", json={"track_ids": [t["id"] for t in tracks[:4]]})
    text = client.get(f"/api/playlists/{pid}/export").text
    assert text.startswith("#EXTM3U") and text.count("#EXTINF") == 4
    # The same playlist as Windows would write it, plus a song this library doesn't have.
    windows = text.replace("\n", "\r\n").replace("Amber Hollow/", "C:\\Users\\me\\Music\\Amber Hollow\\")
    windows += "#EXTINF:200,Nobody - Missing Song\r\nD:\\missing.mp3\r\n"
    r = client.post("/api/playlists/import", json={"text": windows, "name": "Imported"}).json()
    assert r["added"] == 4 and r["missing_count"] == 1


def test_smart_playlist_rules(client, tracks):
    rock = {"conditions": [{"field": "genre", "op": "is", "value": "rock"}], "sort": "title"}
    prev = client.post("/api/smart/preview", json={"rules": rock}).json()
    assert prev["count"] == 5
    newer = {"match": "all", "sort": "year", "conditions": [{"field": "genre", "op": "is", "value": "rock"},
                                                            {"field": "year", "op": "gte", "value": 2009}]}
    assert client.post("/api/smart/preview", json={"rules": newer}).json()["count"] == 3
    bad = client.post("/api/smart/preview", json={"rules": {"conditions": [{"field": "year", "op": "gte", "value": "abc"}]}})
    assert bad.status_code == 400 and "number" in bad.json()["detail"]
    sp = _new(client, "Rock", rules=rock).json()
    assert sp["smart"]
    assert client.post(f"/api/playlists/{sp['id']}/tracks", json={"track_ids": [tracks[0]["id"]]}).status_code == 400
    copy = client.post(f"/api/playlists/{sp['id']}/copy").json()
    assert len(client.get(f"/api/playlists/{copy['id']}").json()["tracks"]) == 5


def test_playlist_cover_is_an_image(client):
    pid = client.get("/api/playlists").json()[0]["id"]
    r = client.get(f"/api/covers/playlist/{pid}", params={"s": 128})
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/")
