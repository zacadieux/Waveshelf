"""Work out a song's artist / title / album / track number from its file name and folders.

Handles names like
  "03 - Daft Punk - Get Lucky.mp3", "1-07 Song.flac", "Artist_-_Title_(Official_Video).m4a",
  "y2mate.com - Artist - Title [320kbps].mp3", "Song Title [dQw4w9WgXcQ].webm" (yt-dlp),
and folders like Music/Artist/Album/…, "Artist - Album (2019)/…", "[2019] Album/…".

Returns several readings, best first; the online lookup tries them in order.
"""
import os
import re
import unicodedata

from . import cleanup

# ------------------------------------------------------------------ junk in file names
_SITE_PREFIX = re.compile(
    r"^\s*(?:y2mate(?:\.com|\.is)?|ytmp3(?:\.cc)?|savefrom(?:\.net)?|mp3juices(?:\.cc)?|onlinevideoconverter(?:\.com)?|"
    r"spotify-?down(?:\.com)?|spotdl|tubidy|snaptube|vidmate|[\w-]+\.(?:com|net|cc|to|io|me|org|ws))\s*[-_–—|:]\s*", re.I)
_TRAIL_TAGS = re.compile(
    r"\s*[\(\[]\s*(?:\d{2,3}\s*k(?:bps)?|hq|hd|high quality|mp3|m4a|flac|explicit|clean|copy|\d{1,2}|www\.[^\])]+|"
    r"[\w-]+\.(?:com|net|cc|to|io))\s*[\)\]]\s*$", re.I)
_TRAIL_WORDS = re.compile(r"(?:\s+-\s+copy|\s+copy|\s+\(\d+\))+\s*$", re.I)
_VIDEO_ID_BRACKET = re.compile(r"\s*\[([A-Za-z0-9_-]{11})\]\s*$")
_VIDEO_ID_DASH = re.compile(r"-([A-Za-z0-9_-]{11})$")
_DASHES = re.compile(r"\s*(?:\s[–—-]{1,2}\s|_-_|\s*\|\s*|\.-\.)\s*")

# Track numbers: "07 ", "07. ", "7 - ", "1-07 ", "101 " (disc 1 track 01), "Track 07 - "
_TRACK = re.compile(r"^(?:track\s*)?(?:(?P<disc>\d)[-.](?P<dtrack>\d{1,2})|(?P<track>\d{1,3}))(?P<sep>\s*[-._)]\s*|\s+)(?=\S)", re.I)

GENERIC_DIRS = {"music", "my music", "musics", "downloads", "download", "mp3", "mp3s", "audio", "songs", "singles",
                "new folder", "unsorted", "misc", "various", "various artists", "va", "compilations", "albums",
                "youtube", "spotify", "soundcloud", "itunes", "media", "library", "itunes media", "playlists",
                "unknown", "unknown artist", "unknown album", "tracks", "temp", "tmp", "incoming", "torrents",
                "loose", "loose files", "loose tracks", "other", "others", "favorites", "favourites", "new", "new music", "home", "users", "shared", "data", "storage", "srv", "mnt", "volume1"}
JUNK_TITLES = re.compile(r"^(?:track|audio\s*track|piste|pista|titel|untitled|unknown|no\s*title|title|audio|"
                         r"new\s*recording|recording|voice|output|file)?\s*[-_#]?\s*\d{0,3}$", re.I)


def _simple(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def is_generic_dir(name: str | None) -> bool:
    return not name or _simple(name) in GENERIC_DIRS


def is_junk_title(title: str | None, stem: str | None = None) -> bool:
    """Title tags that say nothing: "Track 01", "Untitled", "03", or the file name itself."""
    if not title or not title.strip():
        return True
    t = title.strip()
    if JUNK_TITLES.match(t):
        return True
    return bool(stem) and _simple(t) == _simple(stem) and bool(re.search(r"[_\[\]]|\.(mp3|m4a|flac)$|^\d", stem))


def _looks_like_video_id(s: str) -> bool:
    """YouTube IDs are 11 characters with digits, '-'/'_' or mixed case ("dQw4w9WgXcQ"), unlike a word ("Celebration")."""
    return bool(re.search(r"[0-9_-]", s) or re.search(r"[A-Z]", s[1:]))


def clean_stem(stem: str) -> tuple[str, str | None]:
    """File name without extension -> (tidied name, YouTube video id or None)."""
    s = stem.strip()
    video_id = None
    m = _VIDEO_ID_BRACKET.search(s)
    if m:
        video_id, s = m.group(1), s[:m.start()]
    else:
        m = _VIDEO_ID_DASH.search(s)
        if m and _looks_like_video_id(m.group(1)) and " " in s[:m.start()].replace("_", " "):
            video_id, s = m.group(1), s[:m.start()]
    if "_" in s and s.count(" ") < s.count("_"):
        s = s.replace("_", " ")
    s = _SITE_PREFIX.sub("", s)
    previous = None
    while previous != s:
        previous = s
        s = _TRAIL_WORDS.sub("", s)
        s = _TRAIL_TAGS.sub("", s).strip()
    s = re.sub(r"\s{2,}", " ", s).strip(" -_.")
    return s or stem, video_id


def parse_folder(name: str) -> dict:
    """'Daft Punk - Random Access Memories (2013)' -> artist, album, year. '[2013] RAM', '2013 - RAM' too."""
    out = {"artist": None, "album": None, "year": None}
    if is_generic_dir(name):
        return out
    s = name.strip()
    m = re.search(r"\s*[\(\[]((?:19|20)\d{2})[\)\]]\s*", s) or re.match(r"^((?:19|20)\d{2})\s*[-.]\s*", s)
    if m:
        out["year"] = int(m.group(1))
        s = (s[:m.start()] + " " + s[m.end():]).strip()
    s = re.sub(r"\s*[\(\[](?:flac|mp3|320|v0|web|cd|vinyl|deluxe edition|remastered)[^\)\]]*[\)\]]\s*", " ", s, flags=re.I).strip()
    parts = [p.strip() for p in _DASHES.split(s) if p.strip()]
    if len(parts) >= 2:
        out["artist"], out["album"] = parts[0], " - ".join(parts[1:])
    else:
        out["album"] = s or None
    return out


def numbered_folder(names: list[str]) -> bool:
    """True when most files in a folder start with a track number (so "7 Rings.mp3" there is track 7)."""
    if not names:
        return False
    numbered = sum(1 for n in names if re.match(r"^\d{1,3}\D", n))
    return numbered >= max(2, len(names) * 0.6)


def parse_path(path: str, root: str | None = None, numbered: bool = False, tag_artist: str | None = None) -> list[dict]:
    """Readings of a file's path, best first. Each: {title, artist, album, track_no, disc_no, year, video_id}."""
    stem = os.path.splitext(os.path.basename(path))[0]
    name, video_id = clean_stem(stem)

    # Folders below the library root: parent = album, grandparent = artist (if they aren't generic).
    rel_dirs = []
    d = os.path.dirname(os.path.abspath(path))
    root = os.path.abspath(root) if root else None
    while d and d != os.path.dirname(d) and (root is None or d.startswith(root + os.sep)) and len(rel_dirs) < 3:
        rel_dirs.append(os.path.basename(d))
        d = os.path.dirname(d)
    parent = parse_folder(rel_dirs[0]) if rel_dirs else {"artist": None, "album": None, "year": None}
    grand = rel_dirs[1] if len(rel_dirs) > 1 and not is_generic_dir(rel_dirs[1]) else None
    folder_artist = parent["artist"] or grand
    folder_album = parent["album"]
    if folder_album and folder_artist is None and grand is None and not parent["year"]:
        # A lone folder like "Coldplay" right under the library root is more likely an artist than an album
        folder_artist_guess = folder_album
        folder_album = None
    else:
        folder_artist_guess = None

    # Track / disc number
    track_no = disc_no = None
    m = _TRACK.match(name)
    if m:
        explicit_sep = m.group("sep").strip() != "" or (m.group("track") or "").startswith("0") or m.group("disc")
        if explicit_sep or numbered:
            if m.group("disc"):
                disc_no, track_no = int(m.group("disc")), int(m.group("dtrack"))
            else:
                n = int(m.group("track"))
                if n >= 100 and numbered:  # "101" = disc 1 track 01
                    disc_no, track_no = n // 100, n % 100
                elif n < 100 or numbered:
                    track_no = n
            if track_no is not None:
                name = name[m.end():]

    parts = [p.strip() for p in _DASHES.split(name) if p.strip()]
    known_artist = tag_artist or folder_artist
    readings = []

    def add(title, artist, album=folder_album, note=""):
        if not title or is_junk_title(title):
            return
        clean, credit = cleanup.clean_title(title, artist)
        reading = {"title": clean, "artist": (credit or artist), "album": album, "track_no": track_no,
                   "disc_no": disc_no, "year": parent["year"], "video_id": video_id, "how": note}
        if not any(r["title"] == reading["title"] and r["artist"] == reading["artist"] for r in readings):
            readings.append(reading)

    def same(a, b):
        a, b = _simple(a), _simple(b)
        return bool(a and b) and (a == b or a.startswith(b) or b.startswith(a))

    if len(parts) >= 3:
        # "Artist - Album - Title" or "Artist - Title - Something"
        if folder_album and same(parts[1], folder_album):
            add(" - ".join(parts[2:]), parts[0], folder_album, "artist-album-title")
        elif known_artist and same(parts[0], known_artist):
            add(" - ".join(parts[1:]), parts[0], note="artist-title")
        add(" - ".join(parts[2:]), parts[0], parts[1], "artist-album-title")
        add(" - ".join(parts[1:]), parts[0], note="artist-title")
    elif len(parts) == 2:
        left, right = parts
        if known_artist and same(right, known_artist) and not same(left, known_artist):
            add(left, right, note="title-artist")           # "Title - Artist" where the folder/tag names the artist
        elif known_artist and same(left, known_artist):
            add(right, left, note="artist-title")
        add(right, left, note="artist-title")
        add(left, right, note="title-artist (swapped)")
        if known_artist and not same(left, known_artist) and not same(right, known_artist):
            add(name, known_artist, note="whole name, folder artist")
    else:
        add(name, known_artist or folder_artist_guess, note="title, folder artist" if known_artist else
            ("title, folder guess" if folder_artist_guess else "title only"))
        if folder_artist_guess and not known_artist:
            add(name, None, note="title only")
    return readings


def best(path: str, root: str | None = None, numbered: bool = False, tag_artist: str | None = None) -> dict:
    readings = parse_path(path, root, numbered, tag_artist)
    return readings[0] if readings else {"title": os.path.splitext(os.path.basename(path))[0], "artist": None,
                                         "album": None, "track_no": None, "disc_no": None, "year": None, "video_id": None}
