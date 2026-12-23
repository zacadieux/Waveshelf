"""Each account has its own likes, playlists, history, queue and mixes."""
from fastapi.testclient import TestClient

from app.main import app


def _second(client):
    r = client.post("/api/admin/users", json={"username": "second", "password": "secret456"})
    assert r.status_code in (200, 400), r.text
    other = TestClient(app)
    assert other.post("/api/login", json={"username": "second", "password": "secret456"}).status_code == 200
    return other


def test_accounts_are_separate(client, tracks):
    other = _second(client)
    a, b = tracks[-1]["id"], tracks[-2]["id"]
    assert client.put(f"/api/likes/{a}").status_code == 200
    pl = client.post("/api/playlists", json={"name": "Mine only"}).json()
    client.post(f"/api/playlists/{pl['id']}/tracks", json={"track_ids": [a, b]})
    client.post(f"/api/tracks/{a}/played")

    assert a in [t["id"] for t in client.get("/api/likes").json()]
    assert a not in [t["id"] for t in other.get("/api/likes").json()]
    assert not any(t["liked"] for t in (lambda r: r["items"] if isinstance(r, dict) and "items" in r else r)(other.get("/api/tracks", params={"limit": 50}).json())
                   if t["id"] == a)
    assert "Mine only" not in [p["name"] for p in other.get("/api/playlists").json()]
    assert other.get(f"/api/playlists/{pl['id']}").status_code == 404
    assert other.post(f"/api/playlists/{pl['id']}/tracks", json={"track_ids": [a]}).status_code == 404
    assert a in [x["id"] for x in client.get("/api/history").json()["items"]]
    assert a not in [x["id"] for x in other.get("/api/history").json()["items"]]

    q = {"device_id": "d1", "device": "Phone", "items": [{"type": "track", "id": a}, {"type": "track", "id": b}], "idx": 1, "pos": 3}
    assert client.put("/api/playstate", json=q).status_code == 200
    assert client.get("/api/playstate").json()
    assert other.get("/api/playstate").json()["items"] == []
    assert other.get("/api/me").json()["username"] == "second"


def test_suggestion_hides_are_per_account(client):
    from app import db, music_requests
    other = _second(client)
    me, them = client.get("/api/me").json(), other.get("/api/me").json()
    assert me["id"] != them["id"]
    with db.session() as conn:
        artist = conn.execute("SELECT id, name FROM artists LIMIT 1").fetchone()
        conn.execute("INSERT OR REPLACE INTO request_artists VALUES(?,?,?)", (artist["id"], "UCx", 2 ** 40))
        conn.execute("INSERT OR REPLACE INTO request_suggestions VALUES(?,?,?,?,?,?,?,?)",
                     ("MPREb_hideme", artist["id"], "Brand New Record", artist["name"], "2026", "Album", None, 1))
    music_requests.hide_suggestion(me, "MPREb_hideme")
    ids = lambda u: [i["source_id"] for g in music_requests.suggestions(u)["groups"] for i in g["items"]]
    assert "MPREb_hideme" not in ids(me)
    assert "MPREb_hideme" in ids(them)


def test_new_accounts_wait_for_an_admin(client):
    new = TestClient(app)
    r = new.post("/api/signup", json={"username": "newbie", "password": "newbie123"})
    assert r.status_code == 200 and r.json()["pending"]
    assert new.get("/api/me").status_code == 401
    r = new.post("/api/login", json={"username": "newbie", "password": "newbie123"})
    assert r.status_code == 403 and "approve" in r.json()["detail"]
    assert client.get("/api/me").json()["pending_users"] >= 1
    waiting = next(u for u in client.get("/api/admin/users").json() if u["username"] == "newbie")
    assert not waiting["approved"]
    assert new.post(f"/api/admin/users/{waiting['id']}/approve").status_code == 401
    assert client.post(f"/api/admin/users/{waiting['id']}/approve").status_code == 200
    assert new.post("/api/login", json={"username": "newbie", "password": "newbie123"}).status_code == 200
    me = new.get("/api/me").json()
    assert me["username"] == "newbie" and me["requests"] and me["pending_users"] == 0
    assert new.get("/api/requests").status_code == 200  # approved people can use Request
    assert new.post(f"/api/admin/users/{waiting['id']}/approve").status_code == 403


def test_admin_can_reset_password_and_change_admin(client):
    other = _second(client)
    uid = other.get("/api/me").json()["id"]
    assert other.patch(f"/api/admin/users/{uid}", json={"password": "hacked123"}).status_code == 403
    assert client.patch(f"/api/admin/users/{uid}", json={"password": "brandnew1"}).status_code == 200
    assert other.get("/api/me").status_code == 401          # signed out everywhere
    fresh = TestClient(app)
    assert fresh.post("/api/login", json={"username": "second", "password": "secret456"}).status_code == 401
    assert fresh.post("/api/login", json={"username": "second", "password": "brandnew1"}).status_code == 200
    assert client.patch(f"/api/admin/users/{uid}", json={"is_admin": True}).status_code == 200
    assert fresh.get("/api/me").json()["is_admin"]
    me = client.get("/api/me").json()["id"]
    assert client.patch(f"/api/admin/users/{me}", json={"is_admin": False}).status_code == 400
    client.patch(f"/api/admin/users/{uid}", json={"is_admin": False, "password": "secret456"})


def test_usernames_ignore_capitals_and_signups_are_limited(client):
    import app.main as m
    m._signups.clear()
    assert TestClient(app).post("/api/signup", json={"username": "Tester", "password": "whatever1"}).status_code == 400
    assert client.post("/api/admin/users", json={"username": "TESTER", "password": "whatever1"}).status_code == 400
    codes = [TestClient(app).post("/api/signup", json={"username": f"spam{i}", "password": "spam1234"}).status_code
             for i in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[3:] == [429, 429]
    m._signups.clear()
