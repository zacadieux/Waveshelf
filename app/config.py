"""Runtime configuration, read from environment variables."""
import os
import re


def _list(value: str) -> list[str]:
    return [p.strip() for p in re.split(r"[,:;]", value or "") if p.strip()]


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


# Folders containing your music (comma separated). Scanned recursively.
MUSIC_DIRS = _list(os.environ.get("MUSIC_DIRS", "./music"))
# Where the database, cover cache and podcast downloads live.
DATA_DIR = os.path.abspath(os.environ.get("DATA_DIR", "./data"))
PODCAST_DIR = os.path.abspath(os.environ.get("PODCAST_DIR", os.path.join(DATA_DIR, "podcasts")))
COVER_DIR = os.path.join(DATA_DIR, "covers")
# Requests: search YouTube Music for a song or album and download it into the library.
REQUESTS = _bool(os.environ.get("REQUESTS"), True)
# Where requested music is saved. Left unset: the first music folder, filed as Artist/Album/NN Title
# (the music volume must then be writable, i.e. without :ro); if it's read-only, the fallback below.
REQUESTS_DIR = os.path.abspath(os.environ["REQUESTS_DIR"]) if os.environ.get("REQUESTS_DIR") else None
REQUESTS_FALLBACK_DIR = os.path.join(DATA_DIR, "requests")
# Requests from users who aren't admins wait for an admin to approve them.
REQUESTS_NEED_APPROVAL = _bool(os.environ.get("REQUESTS_NEED_APPROVAL"), True)
for _extra in ([REQUESTS_DIR] if REQUESTS_DIR else []) + [REQUESTS_FALLBACK_DIR] if REQUESTS else []:
    if os.path.abspath(_extra) not in [os.path.abspath(d) for d in MUSIC_DIRS] and \
            not any(os.path.abspath(_extra).startswith(os.path.abspath(d) + os.sep) for d in MUSIC_DIRS):
        MUSIC_DIRS = MUSIC_DIRS + [_extra]
DB_PATH = os.path.join(DATA_DIR, "waveshelf.db")

SCAN_ON_START = _bool(os.environ.get("SCAN_ON_START"), True)
# Re-scan the library every N minutes (0 = only on start / manual).
SCAN_INTERVAL_MIN = int(os.environ.get("SCAN_INTERVAL_MIN", "60") or 0)
# Check podcast feeds for new episodes every N hours (0 = manual only).
PODCAST_REFRESH_HOURS = float(os.environ.get("PODCAST_REFRESH_HOURS", "2") or 0)
# Let anyone create an account from the login page (otherwise admins add users).
# Where the sign-in page's "Get the Android app" button leads: the newest Android release of this repository
# on GitHub, or a link of your own (ANDROID_APP_URL). ANDROID_APP=false hides the button.
ANDROID_APP = _bool(os.environ.get("ANDROID_APP"), True)
ANDROID_APP_URL = os.environ.get("ANDROID_APP_URL", "").strip() or None
APP_REPO = os.environ.get("APP_REPO", "zacadieux/Waveshelf").strip()
ALLOW_SIGNUP = _bool(os.environ.get("ALLOW_SIGNUP"), True)  # new accounts still wait for an admin
# Mark the session cookie Secure (set to true when served over HTTPS).
COOKIE_SECURE = _bool(os.environ.get("COOKIE_SECURE"), False)
SESSION_DAYS = int(os.environ.get("SESSION_DAYS", "90"))

# Online music info (MusicBrainz, Cover Art Archive, Wikipedia).
METADATA_LOOKUP = _bool(os.environ.get("METADATA_LOOKUP"), True)
# Album art from the internet: "missing" (only when a folder has none), "always" (prefer official art), "never".
FETCH_COVERS = (os.environ.get("FETCH_COVERS") or "missing").strip().lower()
# Artist photos + short bios from Wikidata/Wikipedia.
ARTIST_INFO = _bool(os.environ.get("ARTIST_INFO"), True)
WIKI_LANG = (os.environ.get("WIKI_LANG") or "en").strip()
# Where album/artist info comes from, in order of preference. MusicBrainz is tried first; the others fill in
# albums it doesn't know, plus missing artwork, genres and artist photos. YouTube Music uses an unofficial API.
METADATA_SOURCES = _list(os.environ.get("METADATA_SOURCES") or "musicbrainz,deezer,itunes,youtube")
# Optional: identify untagged files by their sound (free key from https://acoustid.org/new-application).
ACOUSTID_API_KEY = (os.environ.get("ACOUSTID_API_KEY") or "").strip()

# Podcasts: country for Apple's directory and charts, optional Podcast Index key (free: https://api.podcastindex.org),
# and following YouTube channels/playlists as podcasts (audio pulled with yt-dlp).
PODCAST_COUNTRY = (os.environ.get("PODCAST_COUNTRY") or "us").strip().lower()
PODCASTINDEX_KEY = (os.environ.get("PODCASTINDEX_KEY") or "").strip()
PODCASTINDEX_SECRET = (os.environ.get("PODCASTINDEX_SECRET") or "").strip()
# Downloaded episodes are deleted this many days after everyone subscribed has finished them (0 = keep forever)
# Shows with auto-download on keep this many of their newest episodes on the server
# Keep only this many episodes of each show (newest first; 0 = keep all). Episodes someone is partway
# through, and ones downloaded by hand, are kept as well.
PODCAST_MAX_EPISODES = max(0, int(os.environ.get("PODCAST_MAX_EPISODES", "5")))
PODCAST_AUTO_EPISODES = max(1, int(os.environ.get("PODCAST_AUTO_EPISODES", "2")))
# Speed cap for each podcast episode download, in KB/s (0 = no cap)
PODCAST_DOWNLOAD_KBPS = max(0, int(os.environ.get("PODCAST_DOWNLOAD_KBPS", "2048")))
PODCAST_KEEP_DAYS = float(os.environ.get("PODCAST_KEEP_DAYS", "7"))
# New releases from your artists: check every N hours, show releases from the last N days
NEW_RELEASES = _bool(os.environ.get("NEW_RELEASES"), True)
NEW_RELEASES_HOURS = max(1.0, float(os.environ.get("NEW_RELEASES_HOURS", "24")))
NEW_RELEASE_DAYS = max(7, int(os.environ.get("NEW_RELEASE_DAYS", "120")))
# Songs listeners flag as wrong are listed in this text file
FLAG_FILE = os.environ.get("FLAG_FILE") or os.path.join(DATA_DIR, "flagged-songs.txt")
# Hide duplicate copies of the same song (files on disk are never touched)
HIDE_DUPLICATES = _bool(os.environ.get("HIDE_DUPLICATES"), True)
# How hard to lean on online sources: gentle (half speed), normal, or fast
LOOKUP_PACE = (os.environ.get("LOOKUP_PACE") or "normal").strip().lower()
# Volume leveling: measure how loud songs are (tags first, else ffmpeg in the background)
LEVEL_VOLUME = _bool(os.environ.get("LEVEL_VOLUME"), True)
# Measure the silence at the start and end of each song so players can skip it (files are never changed).
TRIM_SILENCE = _bool(os.environ.get("TRIM_SILENCE"), True)
# Look up lyrics on LRCLIB when a song has no .lrc file or lyrics tag (only when someone opens them)
LYRICS_ONLINE = _bool(os.environ.get("LYRICS_ONLINE"), True)
BACKUP_DAYS = float(os.environ.get("BACKUP_DAYS", "1"))   # back up the database this often (0 = never)
BACKUP_KEEP = max(1, int(os.environ.get("BACKUP_KEEP", "7")))
# Where backups go. Point it at another drive (mounted into the container) so a copy survives losing the data folder.
BACKUP_DIR = os.path.abspath(os.environ.get("BACKUP_DIR") or os.path.join(DATA_DIR, "backups"))
YOUTUBE_PODCASTS = _bool(os.environ.get("YOUTUBE_PODCASTS"), True)
# Netscape-format cookies.txt from a browser signed in to YouTube, for when YouTube asks the server to "confirm you're not a bot"
YOUTUBE_COOKIES = os.environ.get("YOUTUBE_COOKIES") or (os.path.join(DATA_DIR, "youtube-cookies.txt")
                                                        if os.path.exists(os.path.join(DATA_DIR, "youtube-cookies.txt")) else None)

APP_NAME = os.environ.get("APP_NAME", "Waveshelf")
