"""Pure functions that don't need the server."""
import pytest


def test_fold_handles_accents_and_ampersands():
    from app import db
    assert db.fold("Café  Nights!") == db.fold("cafe nights")
    assert db.fold("Simon & Garfunkel") == db.fold("simon and garfunkel")


def test_smart_rules_are_checked():
    from app import smart
    ok = smart.clean({"conditions": [{"field": "plays", "op": "eq", "value": "0"}], "limit": 5000})
    assert ok["limit"] == smart.MAX_LIMIT and ok["conditions"][0]["value"] == 0.0
    with pytest.raises(smart.RuleError):
        smart.clean({"conditions": [{"field": "nope", "op": "is", "value": 1}]})
    with pytest.raises(smart.RuleError):
        smart.clean({"conditions": []})


def test_m3u_parsing():
    from app import playlist_files
    name, entries = playlist_files.parse("\ufeff#EXTM3U\n#PLAYLIST:Mix\n#EXTINF:123,Artist - Song\nmusic/a.mp3\n\n#comment\nb.flac\n")
    assert name == "Mix"
    assert entries[0] == {"path": "music/a.mp3", "artist_title": "Artist - Song", "duration": 123.0}
    assert entries[1]["path"] == "b.flac"


def test_rate_limiter_rests_a_busy_host():
    from app import ratelimit
    ratelimit.slowed_down("example.test", 30, "answered 429")
    with pytest.raises(ratelimit.Busy):
        ratelimit.acquire("example.test", max_wait=0.1)
