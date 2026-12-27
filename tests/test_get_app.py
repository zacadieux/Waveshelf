"""The sign-in page's "Get the Android app" link."""
import httpx
from fastapi.testclient import TestClient

import app.main as m


class _R:
    status_code = 200

    def __init__(self, data): self.data = data
    def raise_for_status(self): pass
    def json(self): return self.data


def test_get_app_points_at_newest_android_release(monkeypatch):
    releases = [
        {"tag_name": "android-v1.5.0", "draft": True, "assets": [{"name": "Waveshelf-1.5.0.apk", "browser_download_url": "https://x/draft.apk"}]},
        {"tag_name": "server-v9", "assets": [{"name": "x.apk", "browser_download_url": "https://x/other.apk"}]},
        {"tag_name": "android-v1.4.2", "assets": [{"name": "Waveshelf-1.4.2.apk.sha256", "browser_download_url": "https://x/sum"},
                                                   {"name": "Waveshelf-1.4.2.apk", "browser_download_url": "https://x/1.4.2.apk"}]},
    ]
    calls = []
    monkeypatch.setattr(m.httpx, "get", lambda *a, **k: calls.append(a) or _R(releases))
    m._app_link.update(url=None, at=0)
    c = TestClient(m.app)  # no sign-in needed
    assert c.get("/api/app").json() == {"android": True}
    r = c.get("/get-app", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://x/1.4.2.apk"
    c.get("/get-app", follow_redirects=False)
    assert len(calls) == 1  # remembered for an hour

    # GitHub unreachable and nothing remembered: the releases page
    m._app_link.update(url=None, at=0)
    def down(*a, **k): raise httpx.ConnectError("offline")
    monkeypatch.setattr(m.httpx, "get", down)
    assert c.get("/get-app", follow_redirects=False).headers["location"] == "https://github.com/zacadieux/Waveshelf/releases"

    monkeypatch.setattr(m.config, "ANDROID_APP", False)
    assert c.get("/get-app", follow_redirects=False).status_code == 404
    assert c.get("/api/app").json() == {"android": False}
