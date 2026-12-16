"""One artist, one entry: merge spellings and collaborations of the same artist.

  * Same name in different casing or accents ("JOYNER LUCAS", "joyner lucas", "Beyonce"/"Beyoncé") -> one artist.
  * Collaborations and features ("Joyner Lucas & Lil Baby", "Joyner Lucas and Chris Brown", "Joyner Lucas x Logic",
    "Joyner Lucas, Will Smith", "Joyner Lucas feat. Eminem") -> the first artist, when that artist also exists
    on their own in the library (so duos and bands like "Simon & Garfunkel" or "Mumford & Sons" stay as
    they are). Features always go to the lead artist. The songs keep showing the full credit.

The name that stays is the best-written one: a name confirmed by an online lookup first, then normal mixed
case over ALL CAPS or all lower case, then the one on the most songs. Albums that only existed twice because
of the split are merged too. Runs after every scan and every online lookup, so variants don't come back.
"""
import logging
import re

from . import db

log = logging.getLogger("waveshelf.artists")
KEEP_APART = {"various artists", "unknown artist", "va", "various"}
_FEAT = re.compile(r"\s+(?:\(|\[)?\s*(?:feat\.?|ft\.?|featuring)\s+", re.I)
_COLLAB = re.compile(r"\s*(?:\s&\s|\s\+\s|,\s*|\s(?:and|x|with|vs\.?|×)\s|\s/\s)\s*", re.I)
_INFO = ("mbid", "artist_type", "area", "begin_year", "end_year", "genres", "bio", "bio_url", "image_path",
         "info_status", "info_checked")


def _lead(name: str) -> tuple[str, bool]:
    """('Joyner Lucas', is_feature) for 'Joyner Lucas feat. X'; (first part, False) for 'A & B'; else (name, False)."""
    m = _FEAT.search(name)
    if m and m.start() > 0:
        return name[:m.start()].strip(), True
    parts = _COLLAB.split(name, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return parts[0].strip(), False
    return name, False


def _score(a: dict) -> tuple:
    name = a["name"]
    letters = [c for c in name if c.isalpha()]
    caps = bool(letters) and all(c.isupper() for c in letters) and len(letters) > 4   # 'ABBA', 'MGMT' are fine
    lower = bool(letters) and all(c.islower() for c in letters)
    return (1 if a["mbid"] else 0, 0 if (caps or lower) else 1, a["songs"], -a["id"])


def _credit_with(name: str, variant: str, canon: str) -> str:
    """'JOYNER LUCAS & Lil Baby' -> 'Joyner Lucas & Lil Baby' (fix the lead artist's spelling in a credit)."""
    if db.fold(name).startswith(db.fold(variant)) and name.lower().startswith(variant.lower()):
        return canon + name[len(variant):]
    return name


def _merge(conn, victim: dict, canon: dict, collab: bool):
    v, c = victim["id"], canon["id"]
    if collab:  # the songs keep showing who else is on them, with the lead artist spelled like the merged one
        lead, _ = _lead(victim["name"])
        for t in conn.execute("SELECT id, artist_credit FROM tracks WHERE artist_id=?", (v,)).fetchall():
            credit = t["artist_credit"] or victim["name"]
            conn.execute("UPDATE tracks SET artist_credit=? WHERE id=?", (_credit_with(credit, lead, canon["name"]), t["id"]))
    else:
        for t in conn.execute("SELECT id, artist_credit FROM tracks WHERE artist_id=? AND artist_credit IS NOT NULL", (v,)).fetchall():
            conn.execute("UPDATE tracks SET artist_credit=? WHERE id=?",
                         (_credit_with(t["artist_credit"], victim["name"], canon["name"]), t["id"]))
    conn.execute("UPDATE tracks SET artist_id=? WHERE artist_id=?", (c, v))
    conn.execute("UPDATE albums SET artist_id=? WHERE artist_id=?", (c, v))
    conn.execute("UPDATE artist_keys SET artist_id=? WHERE artist_id=?", (c, v))
    for table in ("artist_links", "new_releases"):
        try:
            conn.execute(f"UPDATE OR IGNORE {table} SET artist_id=? WHERE artist_id=?", (c, v))
            conn.execute(f"DELETE FROM {table} WHERE artist_id=?", (v,))
        except Exception:
            pass
    if not collab:  # same artist: keep any photo/bio the other spelling had
        sets = ", ".join(f"{k} = COALESCE({k}, (SELECT {k} FROM artists WHERE id=?))" for k in _INFO)
        conn.execute(f"UPDATE artists SET {sets} WHERE id=?", (*([v] * len(_INFO)), c))
    conn.execute("DELETE FROM artists WHERE id=?", (v,))


def _merge_albums(conn) -> int:
    """Albums by the same artist with the same title (differing only in case/accents) become one."""
    merged = 0
    groups: dict[tuple, list] = {}
    for a in conn.execute("SELECT id, title, artist_id, cover_path, mb_release_id FROM albums").fetchall():
        groups.setdefault((a["artist_id"], db.fold(a["title"])), []).append(dict(a))
    for (artist_id, key), albums in groups.items():
        if len(albums) < 2 or not key:
            continue
        if len({a["mb_release_id"] for a in albums if a["mb_release_id"]}) > 1:
            continue  # two different releases with the same name (e.g. a 2004 and a 2018 album): keep both
        keep = max(albums, key=lambda a: (1 if a["mb_release_id"] else 0, 1 if a["cover_path"] else 0,
                                          conn.execute("SELECT COUNT(*) FROM tracks WHERE album_id=?", (a["id"],)).fetchone()[0], -a["id"]))
        for a in albums:
            if a["id"] == keep["id"]:
                continue
            conn.execute("UPDATE tracks SET album_id=? WHERE album_id=?", (keep["id"], a["id"]))
            conn.execute("UPDATE album_keys SET album_id=? WHERE album_id=?", (keep["id"], a["id"]))
            if not keep["cover_path"] and a["cover_path"]:
                conn.execute("UPDATE albums SET cover_path=? WHERE id=?", (a["cover_path"], keep["id"]))
                keep["cover_path"] = a["cover_path"]
            conn.execute("DELETE FROM albums WHERE id=?", (a["id"],))
            merged += 1
    return merged


def credit_for(conn, artist_id: int, raw: str, credit: str | None) -> str | None:
    """Credit to show for a song whose tag artist ('JOYNER LUCAS & Lil Baby') maps to a merged artist
    ('Joyner Lucas'): the full credit with the lead artist's spelling fixed. None when it's just the artist."""
    if credit or not raw:
        return credit
    row = conn.execute("SELECT name FROM artists WHERE id=?", (artist_id,)).fetchone()
    if not row or db.fold(raw) == db.fold(row["name"]):
        return None
    lead, _ = _lead(raw)
    return _credit_with(raw, lead, row["name"]) if db.fold(lead) == db.fold(row["name"]) else None


def consolidate(conn) -> dict:
    artists = {a["id"]: dict(a) for a in conn.execute(
        """SELECT a.id, a.name, a.mbid, (SELECT COUNT(*) FROM tracks t WHERE t.artist_id=a.id) AS songs FROM artists a""")}
    if not artists:
        return {"artists": 0, "albums": 0}
    # 1. spellings of the same name
    by_key: dict[str, list] = {}
    for a in artists.values():
        k = db.fold(a["name"])
        if k and k not in KEEP_APART:
            by_key.setdefault(k, []).append(a)
    canon_of: dict[str, dict] = {}
    merged = 0
    for k, group in by_key.items():
        best = max(group, key=_score)
        canon_of[k] = best
        for a in group:
            if a["id"] != best["id"]:
                _merge(conn, a, best, collab=False)
                merged += 1
    # 2. collaborations and features -> the lead artist
    for k, a in list((k, g) for k, g in canon_of.items()):
        lead, feature = _lead(a["name"])
        lead_key = db.fold(lead)
        if lead_key == k or not lead_key or lead_key in KEEP_APART:
            continue
        target = canon_of.get(lead_key)
        if target is None:
            if not feature:
                continue  # 'Simon & Garfunkel': there is no 'Simon' on their own, so it's a name, not a pairing
            target_id = conn.execute("INSERT INTO artists(name, sort_name) VALUES(?,?)", (lead, db.sort_key_text(lead))).lastrowid
            target = {"id": target_id, "name": lead, "mbid": None, "songs": 0}
            canon_of[lead_key] = target
        if target["id"] == a["id"]:
            continue
        _merge(conn, a, target, collab=True)
        canon_of.pop(k, None)
        merged += 1
    albums = _merge_albums(conn)
    if merged or albums:
        log.info("Merged %d artist spellings/collaborations and %d duplicate albums", merged, albums)
    return {"artists": merged, "albums": albums}


def run() -> dict:
    with db.session() as conn:
        return consolidate(conn)
