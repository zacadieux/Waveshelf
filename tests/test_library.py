def test_scan_finds_every_song_once(tracks):
    titles = sorted(t["title"] for t in tracks)
    assert titles == sorted(["Cedar Line", "Low Fire", "Neon Mile", "Café Nights", "Overtime", "Clock Out", "High Voltage Hum"])


def test_copy_named_file_is_hidden_as_duplicate(client):
    dups = client.get("/api/admin/duplicates").json()
    items = dups if isinstance(dups, list) else dups.get("items", dups.get("duplicates", []))
    assert any("(1)" in (d.get("path") or "") for d in items)


def test_albums_and_more_by(client):
    albums = {a["title"]: a for a in client.get("/api/albums").json()}
    assert {"Pine Smoke", "Night Shift", "Second Shift", "Volts"} <= set(albums)
    night = client.get(f"/api/albums/{albums['Night Shift']['id']}").json()
    assert [m["title"] for m in night["more"]] == ["Second Shift"]


def test_search_ignores_accents_and_punctuation(client):
    assert any(t["title"] == "Café Nights" for t in client.get("/api/search", params={"q": "cafe"}).json()["tracks"])
    found = client.get("/api/search", params={"q": "acdc"}).json()
    assert any("AC/DC" in a["name"] for a in found["artists"])


def test_song_info(client, tracks):
    info = client.get(f"/api/tracks/{tracks[0]['id']}/info").json()
    assert info["format"] == "MP3" and info["plays"] == 0 and info["size"] > 0
    assert "path" in info  # the test user is the admin


def test_history_likes_and_plays(client, tracks):
    tid = tracks[1]["id"]
    assert client.post(f"/api/tracks/{tid}/played").status_code == 200
    assert client.put(f"/api/likes/{tid}").status_code == 200
    hist = client.get("/api/history").json()
    assert hist["items"][0]["id"] == tid
    assert any(t["id"] == tid for t in client.get("/api/likes").json())
    assert client.get(f"/api/tracks/{tid}/info").json()["plays"] == 1


def test_security_and_cache_headers(client):
    r = client.get("/api/me")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "SAMEORIGIN"
    page = client.get("/").text
    css = page.split('href="/static/app.css?v=')[1].split('"')[0]
    assert "immutable" in client.get(f"/static/app.css?v={css}").headers["cache-control"]


def test_signed_out_requests_are_refused(library):
    from fastapi.testclient import TestClient
    from app.main import app
    assert TestClient(app).get("/api/albums").status_code == 401
