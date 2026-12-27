"""Every online source is paced, and YouTube pushing back rests it."""
import ast
import pathlib

import pytest

from app import podcast_sources, ratelimit

# Playback streams what someone is listening to right now; it isn't a lookup or a download.
NOT_PACED = {"_relay"}
NET = {("httpx", "get"), ("httpx", "post"), ("httpx", "stream"), ("client", "get"), ("client", "post")}
PACING = {"acquire", "_throttle", "_get", "http_get", "fetch", "_yt_call", "_ytdlp"}


def _calls(fn):
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute):
                base = f.value.func.id if isinstance(f.value, ast.Call) and isinstance(f.value.func, ast.Name) \
                    else getattr(f.value, "id", None)
                yield base, f.attr
            elif isinstance(f, ast.Name):
                yield None, f.id


def test_every_outgoing_request_is_paced():
    unpaced = []
    for path in pathlib.Path("app").glob("*.py"):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name in NOT_PACED:
                continue
            calls = set(_calls(fn))
            if calls & NET and not {name for _, name in calls} & PACING:
                unpaced.append(f"{path.name}:{fn.lineno} {fn.name}")
    assert not unpaced, "online requests without pacing (ratelimit.acquire): " + ", ".join(unpaced)


class _Refusing:
    def __init__(self, opts): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def extract_info(self, *a, **k): raise RuntimeError("ERROR: [youtube] abc: Sign in to confirm you're not a bot")


def test_youtube_pushback_rests_youtube(monkeypatch):
    import yt_dlp
    monkeypatch.setattr(yt_dlp, "YoutubeDL", _Refusing)
    monkeypatch.setattr(ratelimit, "acquire", lambda host, max_wait=None: None)
    ratelimit._state.clear()
    with pytest.raises(ratelimit.Busy):
        podcast_sources.youtube_download("abcdefghijk", "/tmp/never")
    rested = {s["host"] if "host" in s else s.get("name"): s for s in ratelimit.snapshot()}
    assert ratelimit._st("www.youtube.com")["rest_until"] > 0
    assert ratelimit._st("download:www.youtube.com")["rest_until"] > 0
    assert rested  # shows up in Settings → online sources
    ratelimit._state.clear()


def test_other_youtube_errors_are_not_pushback():
    assert podcast_sources.youtube_pushback(RuntimeError("Video unavailable")) is None
    assert podcast_sources.youtube_pushback(RuntimeError("HTTP Error 429: Too Many Requests")) > 0
    ratelimit._state.clear()
