"""Measuring the silence at the start and end of songs, so players can skip it."""
import subprocess

from app import db, loudness


def _make(path, lead, tone, tail):
    parts, inputs, n = [], [], 0
    for kind, secs in (("anullsrc=r=44100:cl=mono", lead), ("sine=f=440", tone), ("anullsrc=r=44100:cl=mono", tail)):
        if secs > 0:
            inputs += ["-f", "lavfi", "-t", str(secs), "-i", kind]
            parts.append(f"[{n}]aformat=sample_rates=44100:channel_layouts=mono[a{n}]")
            n += 1
    graph = ";".join(parts) + ";" + "".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1"
    subprocess.run(["ffmpeg", "-v", "error", "-y", *inputs, "-filter_complex", graph, str(path)], check=True)


def test_silence_edges(tmp_path):
    padded, tight, hidden = tmp_path / "p.flac", tmp_path / "t.flac", tmp_path / "h.flac"
    _make(padded, 2, 20, 4)
    _make(tight, 0, 20, 0)
    _make(hidden, 35, 10, 0)  # silent for longer than we look: left alone
    lead, tail = loudness.silence_edges(str(padded), 26)
    assert 1.8 < lead < 2.0 and 3.7 < tail < 4.0
    assert loudness.silence_edges(str(tight), 20) == (0.0, 0.0)
    assert loudness.silence_edges(str(hidden), 45) == (0.0, 0.0)


def test_library_songs_get_measured(client, tracks):
    loudness.run()
    with db.session() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tracks WHERE lead_trim IS NULL").fetchone()[0] == 0
    got = client.get("/api/tracks", params={"limit": 5}).json()
    rows = got["items"] if isinstance(got, dict) else got
    assert all("lead_trim" in t and "tail_trim" in t for t in rows)
