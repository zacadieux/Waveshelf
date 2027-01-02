"""Putting a backup back: from Settings, from an uploaded file, and on a server that lost its database."""
import os

from fastapi.testclient import TestClient

from app import backup, db
from app.main import app


def test_restore_from_settings_undoes_changes(client):
    before = backup.make()
    client.post("/api/playlists", json={"name": "Made after the backup"})
    assert any(p["name"] == "Made after the backup" for p in client.get("/api/playlists").json())
    r = client.post(f"/api/admin/backups/{before['name']}/restore")
    assert r.status_code == 200 and r.json()["users"] >= 1
    assert not any(p["name"] == "Made after the backup" for p in client.get("/api/playlists").json())
    saved = [b["name"] for b in client.get("/api/admin/backups").json()["backups"]]
    assert any("before-restore" in n for n in saved)          # how it was is kept, so it can be undone
    undo = next(n for n in saved if "before-restore" in n)
    client.post(f"/api/admin/backups/{undo}/restore")
    assert any(p["name"] == "Made after the backup" for p in client.get("/api/playlists").json())


def test_uploads_are_checked(client):
    assert client.post("/api/admin/backups/upload", content=b"not a database at all" * 100).status_code == 400
    path = os.path.join(backup.DIR, backup.listing()[0]["name"])
    with open(path, "rb") as f:
        r = client.post("/api/admin/backups/upload", content=f.read())
    assert r.status_code == 200 and "uploaded" in r.json()["name"]
    assert TestClient(app).post(f"/api/admin/backups/{r.json()['name']}/restore").status_code == 401
    assert client.post("/api/admin/backups/..%2Fwaveshelf.db/restore").status_code != 200
    assert client.post("/api/admin/backups/waveshelf.db/restore").status_code == 404


def test_empty_server_can_pick_up_where_it_left_off(client):
    keep = backup.make()["name"]
    names = {u["username"] for u in client.get("/api/admin/users").json()}
    # the server loses its accounts (e.g. a fresh database because the data drive didn't mount)
    with db.session() as conn:
        conn.execute("DELETE FROM users")
    fresh = TestClient(app)
    assert fresh.get("/api/status").json()["needs_setup"]
    found = fresh.get("/api/setup/backups").json()["backups"]
    assert keep in [b["name"] for b in found] and found[0]["users"] >= 1
    assert fresh.post(f"/api/setup/restore/{keep}").status_code == 200
    assert not fresh.get("/api/status").json()["needs_setup"]
    assert fresh.post("/api/login", json={"username": "tester", "password": "secret123"}).status_code == 200
    assert names <= {u["username"] for u in fresh.get("/api/admin/users").json()}
    # once set up, the no-sign-in restore is closed
    assert TestClient(app).get("/api/setup/backups").status_code == 403
    assert TestClient(app).post(f"/api/setup/restore/{keep}").status_code == 403
