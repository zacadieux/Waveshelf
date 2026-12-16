"""Tidy tags that came from video sites and download tools.

"Joyner Lucas ft Blackbear - Anxiety Wins (Official Video) "ADHD 2""  ->
    title "Anxiety Wins", credit "Joyner Lucas feat. Blackbear"
"""
import re
import unicodedata

# Parenthesised / bracketed bits that describe the upload, not the song.
_JUNK_WORDS = (r"official|video|audio|lyrics?|visuali[sz]er|music\s*video|\bmv\b|m/v|\bhd\b|\bhq\b|\b4k\b|1080p|"
               r"starring|directed|\bdir\.|prod\.?|produced\s+by|explicit|clean\s+version|full\s+song|out\s+now|"
               r"premiere|official\s+trailer|color\s*coded|eng\s*sub|subtitulado|letra|unofficial|"
               r"officiel|oficial|ufficiale|offizielles?|clip\s+officiel")
_JUNK = re.compile(r"\s*[\(\[\{【][^\)\]\}】]*?(?:" + _JUNK_WORDS + r")[^\)\]\}】]*[\)\]\}】]", re.I)
_TRAIL_QUOTE = re.compile(r"\s*[\"“„][^\"”“]{1,60}[\"”]\s*$")           # 'Song "Album Name"'
_TRAIL_BAR = re.compile(r"\s+[|｜]\s+.*$")                                  # 'Song | Official Video'
# The same tags without brackets at the end: 'Song - Official Video', 'Song Official Audio', 'Song - Lyric Video',
# 'Song Clip Officiel'. Only phrases that clearly describe an upload (they say "official", or "music/lyric video").
_TRAIL_TAG = re.compile(
    r"\s*(?:[-–—:~]\s*)?(?:"
    r"(?:official|oficial|officiel|ufficiale)\s+(?:hd\s+|4k\s+|hq\s+|music\s+|lyrics?\s+|animated\s+|audio\s+)?"
    r"(?:music\s+)?(?:video|audio|visuali[sz]er|clip|lyrics?)(?:\s+(?:hd|4k|hq))?"
    r"|(?:music|lyrics?)\s+video(?:\s+(?:hd|4k))?"
    r"|(?:clip|video|v[ií]deo|audio)\s+(?:officiel|oficial|ufficiale)"
    r")\s*$", re.I)
_TRAIL_FEAT = re.compile(r"\s*[\(\[]?\s*\b(?:ft|feat|featuring)\b\.?\s+([^\)\]]+?)\s*[\)\]]?\s*$", re.I)
_FT = re.compile(r"\s+\b(?:ft|feat|featuring)\b\.?\s+", re.I)
_SPLIT = re.compile(r"\s*(?:,|&|\+|\s x\s|\bft\b\.?|\bfeat\b\.?|\bfeaturing\b|\bwith\b|\band\b)\s*", re.I)
_PARENS = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")
# A track number at the start of a title: "01 Song", "01. Song", "1. Song", "3 - Song", "1-07 Song", "Track 03 - Song".
# Not "7 Rings", "99 Problems", "1999" or "22": a bare number without a leading zero or a separator is part of the title.
_LEAD_NUM = re.compile(r"^\s*(?:track\s*)?(?:\d{1,2}\s*[-.]\s*)?(?:0\d{1,2}(?:\s*[-._)]\s*|\s+)|\d{1,3}(?:\s*[.)]\s*|\s+-\s+|\s*_\s*))(?=\S)", re.I)

# Album names that download tools and folders use instead of a real album.
GENERIC_ALBUMS = {"music", "musics", "my music", "downloads", "download", "youtube", "youtube music", "songs",
                  "singles", "new folder", "unknown album", "unknown", "misc", "miscellaneous", "audio", "mp3",
                  "mp3s", "playlist", "tracks", "various", "untitled", "album", "spotify", "soundcloud", "tiktok"}
JUNK_GENRES = {"music", "other", "unknown", "none", "misc", "default", "genre", "audio", "entertainment",
               "people & blogs", "people and blogs", "film & animation", "gaming", "comedy", "education"}


def _simple(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def is_generic_album(name: str | None) -> bool:
    return _simple(name) in GENERIC_ALBUMS


def clean_genre(genre: str | None) -> str | None:
    if not genre or genre.strip().lower() in JUNK_GENRES:
        return None
    return genre.strip()


def tidy_credit(credit: str) -> str:
    """'Joyner Lucas ft Blackbear' -> 'Joyner Lucas feat. Blackbear'"""
    return _FT.sub(" feat. ", credit.strip())


def primary_artist(credit: str | None) -> str | None:
    """'Joyner Lucas & Lil Baby' -> 'Joyner Lucas'"""
    if not credit:
        return None
    first = _SPLIT.split(credit.strip(), maxsplit=1)[0].strip()
    return first or credit.strip()


def lead_credit(credit: str | None) -> str | None:
    """'Joyner Lucas feat. Blackbear' -> 'Joyner Lucas'; 'Joyner Lucas & Lil Baby' stays as is."""
    if not credit:
        return None
    return re.split(r"\s+\b(?:feat|ft|featuring)\b\.?\s+", credit, maxsplit=1, flags=re.I)[0].strip() or credit


def without_parens(title: str) -> str:
    return _PARENS.sub("", title).strip() or title


def strip_track_number(title: str | None) -> str | None:
    if not title:
        return title
    t = _LEAD_NUM.sub("", title, count=1).strip()
    return t if t and not t.isdigit() else title


def strip_tags(title: str | None) -> str | None:
    """Only remove upload tags ('(Official Video)', '- Official Audio', '[Lyrics]'…); nothing else changes.
    Used to tidy titles that are already in the library."""
    if not title:
        return title
    t = strip_track_number(title.strip())
    previous = None
    while previous != t:
        previous = t
        t = _JUNK.sub("", t).strip()
        t = _TRAIL_TAG.sub("", t).strip()
    return t or title


def clean_title(title: str, artist: str | None = None) -> tuple[str, str | None]:
    """Returns (clean title, artist credit found in the title or None)."""
    original = (title or "").strip()
    t = strip_track_number(_TRAIL_BAR.sub("", original))
    credit = None
    if " - " in t:
        left, right = (p.strip() for p in t.split(" - ", 1))
        a = _simple(artist)
        if left and right and (not a or _simple(left).startswith(a) or _simple(primary_artist(left)) == a
                               or a.startswith(_simple(primary_artist(left)))):
            credit, t = left, right
    previous = None
    while previous != t:  # strip repeatedly: 'Song (Official Video) "Album"'
        previous = t
        t = _JUNK.sub("", t).strip()
        t = _TRAIL_TAG.sub("", t).strip()
        t = _TRAIL_QUOTE.sub("", t).strip()
    if " - " in t and artist:  # 'Song (Official Video) - Artist' -> 'Song'
        left, right = (p.strip() for p in t.rsplit(" - ", 1))
        if left and _simple(right) == _simple(artist):
            t = left
    m = _TRAIL_FEAT.search(t)
    if m and m.start() > 0:
        feat = m.group(1).strip()
        t = t[:m.start()].strip(" -")
        if credit or artist:
            credit = f"{credit or artist} feat. {feat}"
    if credit:
        credit = tidy_credit(credit)
        if artist and _simple(credit) == _simple(artist):
            credit = None
    return (t or original), credit
