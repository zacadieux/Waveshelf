"""Playlist files: export a playlist as .m3u8 and import .m3u/.m3u8 files from other players.

Imported entries are matched to the library by file path first (the full path, then the last folders
and the file name, so a playlist made on another computer still finds the songs), then by the
"Artist - Title" line most players write, then by the file name.
"""
import os
import re

from . import config, db

MAX_BYTES = 2_000_000
_EXTINF = re.compile(r"#EXTINF:\s*(-?\d+(?:\.\d+)?)?[^,]*,(.*)")


def relative_path(path: str) -> str:
    for root in config.MUSIC_DIRS:
        root = os.path.abspath(root)
        if os.path.abspath(path).startswith(root.rstrip(os.sep) + os.sep):
            return os.path.relpath(path, root).replace(os.sep, "/")
    return path


def export(name: str, tracks: list[dict]) -> str:
    lines = ["#EXTM3U", f"#PLAYLIST:{name}"]
    for t in tracks:
        lines.append(f"#EXTINF:{int(round(t.get('duration') or -1))},{t['artist']} - {t['title']}")
        lines.append(relative_path(t["path"]))
    return "\n".join(lines) + "\n"


def parse(text: str) -> tuple[str | None, list[dict]]:
    """(playlist name if the file has one, entries [{path, artist_title, duration}])."""
    name, entries, info = None, [], None
    for raw in text.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue
        if line.startswith("#PLAYLIST:"):
            name = line[10:].strip() or None
        elif line.startswith("#EXTINF"):
            m = _EXTINF.match(line)
            info = {"artist_title": m.group(2).strip() if m else "", "duration": float(m.group(1)) if m and m.group(1) else None}
        elif line.startswith("#"):
            continue
        else:
            entries.append({"path": line, **(info or {"artist_title": "", "duration": None})})
            info = None
    return name, entries


def _parts(path: str) -> list[str]:
    path = re.sub(r"^[a-zA-Z]+://[^/]*", "", path)  # file:///… or http://host/…
    path = path.replace("\\", "/")
    from urllib.parse import unquote
    return [p for p in unquote(path).split("/") if p and p not in (".", "..") and not re.fullmatch(r"[a-zA-Z]:", p)]


def _stem(name: str) -> str:
    return db.fold(os.path.splitext(name)[0])


class Matcher:
    def __init__(self, conn):
        self.by_path, self.by_suffix, self.by_artist_title, self.by_title, self.by_stem = {}, {}, {}, {}, {}
        for r in conn.execute("SELECT t.id, t.path, t.title, COALESCE(t.artist_credit, a.name) AS artist, t.duration "
                              "FROM tracks t JOIN artists a ON a.id=t.artist_id"):
            self.by_path[r["path"]] = r["id"]
            parts = [p.lower() for p in _parts(r["path"])]
            for n in (3, 2):
                if len(parts) >= n:
                    self.by_suffix.setdefault("/".join(parts[-n:]), r["id"])
            self.by_stem.setdefault(_stem(parts[-1]) if parts else "", r["id"])
            title, artist = db.fold(r["title"]), db.fold(r["artist"])
            self.by_artist_title.setdefault(f"{artist}|{title}", r["id"])
            self.by_title.setdefault(title, []).append((r["id"], artist))

    def match(self, entry: dict) -> int | None:
        path = entry["path"]
        if path in self.by_path:
            return self.by_path[path]
        parts = [p.lower() for p in _parts(path)]
        for n in (3, 2):
            if len(parts) >= n and "/".join(parts[-n:]) in self.by_suffix:
                return self.by_suffix["/".join(parts[-n:])]
        at = entry.get("artist_title") or ""
        if " - " in at:
            artist, title = at.split(" - ", 1)
            hit = self.by_artist_title.get(f"{db.fold(artist)}|{db.fold(title)}")
            if hit:
                return hit
            hits = self.by_title.get(db.fold(title), [])
            a = db.fold(artist)
            for tid, art in hits:  # "Joyner Lucas" vs "Joyner Lucas feat. X"
                if a and (art.startswith(a) or a.startswith(art)):
                    return tid
        if parts:
            stem = _stem(parts[-1])
            if stem in self.by_stem:
                return self.by_stem[stem]
            # "03 - Artist - Title.mp3" / "Artist - Title.mp3"
            bits = [b.strip() for b in os.path.splitext(_parts(path)[-1])[0].split(" - ")]
            bits = [b for b in bits if not b.isdigit()]
            if len(bits) >= 2:
                hit = self.by_artist_title.get(f"{db.fold(bits[-2])}|{db.fold(bits[-1])}")
                if hit:
                    return hit
        return None
