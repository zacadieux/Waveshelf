"""Test setup: a small music library made with ffmpeg in a temporary folder, a fresh database, and
the server with everything that goes online switched off. Run with:  python -m pytest tests"""
import os
import shutil
import subprocess
import sys
import tempfile

import pytest

ROOT = tempfile.mkdtemp(prefix="waveshelf-test-")
MUSIC = os.path.join(ROOT, "music")
os.environ.update(MUSIC_DIRS=MUSIC, DATA_DIR=os.path.join(ROOT, "data"), SCAN_ON_START="false",
                  SCAN_INTERVAL_MIN="0", METADATA_LOOKUP="0", NEW_RELEASES="0", LYRICS_ONLINE="0",
                  BACKUP_DAYS="0", LEVEL_VOLUME="0", LISTENBRAINZ_URL="http://127.0.0.1:9")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

LIBRARY = [
    # artist, album, genre, year, titles
    ("Amber Hollow", "Pine Smoke", "Folk", 1998, ["Cedar Line", "Low Fire"]),
    ("Copper Lane", "Night Shift", "Rock", 2005, ["Neon Mile", "Café Nights"]),
    ("Copper Lane", "Second Shift", "Rock", 2009, ["Overtime", "Clock Out"]),
    ("AC/DC Tribute", "Volts", "Rock", 2011, ["High Voltage Hum"]),
]


def _make(path, title, artist, album, genre, year, n, freq):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=f={freq}:d={4 + n}",
                    "-b:a", "32k", "-metadata", f"title={title}", "-metadata", f"artist={artist}",
                    "-metadata", f"album={album}", "-metadata", f"genre={genre}", "-metadata", f"date={year}",
                    "-metadata", f"track={n}", path], check=True)


@pytest.fixture(scope="session")
def library():
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is needed to make test files")
    freq = 300
    for artist, album, genre, year, titles in LIBRARY:
        for n, title in enumerate(titles, 1):
            freq += 37
            _make(os.path.join(MUSIC, artist.replace("/", "-"), album, f"{n:02d} {title}.mp3"),
                  title, artist, album, genre, year, n, freq)
    # A "(1)" copy: Waveshelf treats it as a duplicate and keeps the plain name.
    src = os.path.join(MUSIC, "Amber Hollow", "Pine Smoke", "01 Cedar Line.mp3")
    shutil.copy(src, src.replace(".mp3", " (1).mp3"))
    from app import db, scanner
    db.init()
    scanner.scan()
    yield MUSIC
    shutil.rmtree(ROOT, ignore_errors=True)


@pytest.fixture(scope="session")
def client(library):
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    assert c.post("/api/setup", json={"username": "tester", "password": "secret123"}).status_code == 200
    assert c.post("/api/login", json={"username": "tester", "password": "secret123"}).status_code == 200
    return c


@pytest.fixture(scope="session")
def tracks(client):
    out = []
    for a in client.get("/api/albums").json():
        out += client.get(f"/api/albums/{a['id']}").json()["tracks"]
    return out
