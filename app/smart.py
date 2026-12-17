"""Smart playlists: a saved set of rules ("genre contains rock", "added in the last 30 days",
"played fewer than 3 times") that is worked out again every time the playlist opens.

Rules are stored as JSON in playlists.rules:
    {"match": "all" | "any",
     "conditions": [{"field": "genre", "op": "contains", "value": "rock"}, ...],
     "sort": "random" | "added" | "plays" | "recent" | "title" | "artist" | "year" | "year_desc",
     "limit": 0..1000}
Everything is turned into SQL with parameters; values are never pasted into the query text.
"""
import json
import time

FIELDS = {
    # field: (kind, label)
    "title": ("text", "Title"),
    "artist": ("text", "Artist"),
    "album": ("text", "Album"),
    "genre": ("text", "Genre"),
    "year": ("number", "Year"),
    "plays": ("number", "Times played"),
    "duration": ("number", "Length (minutes)"),
    "added": ("days", "Date added"),
    "last_played": ("days", "Last played"),
    "liked": ("bool", "Liked"),
}
OPS = {
    "text": ("contains", "not_contains", "is", "is_not", "starts"),
    "number": ("eq", "gte", "lte"),
    "days": ("within", "not_within"),
    "bool": ("is",),
}
SORTS = ("random", "added", "plays", "recent", "title", "artist", "year", "year_desc")
MAX_LIMIT = 1000
MAX_CONDITIONS = 12

_PLAYS = "(SELECT COUNT(*) FROM plays p WHERE p.track_id=t.id AND p.user_id=:uid)"
_LAST = "(SELECT MAX(p.played_at) FROM plays p WHERE p.track_id=t.id AND p.user_id=:uid)"
_TEXT_COL = {
    "title": "t.title",
    "artist": "COALESCE(t.artist_credit, a.name)",
    "album": "al.title",
    "genre": "COALESCE(t.genre, al.genre, '')",
}


class RuleError(ValueError):
    pass


def init(conn) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(playlists)")}
    if "rules" not in cols:
        conn.execute("ALTER TABLE playlists ADD COLUMN rules TEXT")


def clean(rules) -> dict:
    """Check and normalise rules sent by the app. Raises RuleError with a readable message."""
    if not isinstance(rules, dict):
        raise RuleError("Rules are missing.")
    conds = rules.get("conditions") or []
    if not isinstance(conds, list) or not conds:
        raise RuleError("Add at least one rule.")
    if len(conds) > MAX_CONDITIONS:
        raise RuleError(f"Use at most {MAX_CONDITIONS} rules.")
    out = []
    for c in conds:
        field, op, value = (c or {}).get("field"), (c or {}).get("op"), (c or {}).get("value")
        if field not in FIELDS:
            raise RuleError(f"Unknown rule: {field}")
        kind, label = FIELDS[field]
        if op not in OPS[kind]:
            raise RuleError(f"“{label}” can't be used that way.")
        if kind == "text":
            value = str(value or "").strip()[:200]
            if not value:
                raise RuleError(f"Type something for “{label}”.")
        elif kind == "bool":
            value = bool(value) if not isinstance(value, str) else value.lower() in ("1", "true", "yes")
        else:
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise RuleError(f"“{label}” needs a number.")
            if value < 0 or value > 100000:
                raise RuleError(f"“{label}” is out of range.")
        out.append({"field": field, "op": op, "value": value})
    sort = rules.get("sort") if rules.get("sort") in SORTS else "random"
    try:
        limit = int(rules.get("limit") or 0)
    except (TypeError, ValueError):
        limit = 0
    limit = max(0, min(limit, MAX_LIMIT))
    return {"match": "any" if rules.get("match") == "any" else "all", "conditions": out, "sort": sort, "limit": limit}


def _condition(c: dict, params: dict, i: int) -> str:
    field, op, v = c["field"], c["op"], c["value"]
    key = f"v{i}"
    kind = FIELDS[field][0]
    if kind == "text":
        from . import db
        col = f"ws_fold({_TEXT_COL[field]})"
        folded = db.fold(v)
        esc = folded.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        if op in ("contains", "not_contains"):
            params[key] = f"%{esc}%"
            return f"{col} {'NOT ' if op == 'not_contains' else ''}LIKE :{key} ESCAPE '\\'"
        if op == "starts":
            params[key] = f"{esc}%"
            return f"{col} LIKE :{key} ESCAPE '\\'"
        params[key] = folded
        return f"{col} {'=' if op == 'is' else '<>'} :{key}"
    if kind == "bool":
        return "l.track_id IS NOT NULL" if v else "l.track_id IS NULL"
    if kind == "days":
        params[key] = int(time.time() - v * 86400)
        col = "t.added_at" if field == "added" else _LAST
        if op == "within":
            return f"{col} >= :{key}"
        return f"({col} IS NULL OR {col} < :{key})"
    # numbers
    col = {"year": "COALESCE(t.year, al.year)", "plays": _PLAYS, "duration": "(t.duration / 60.0)"}[field]
    params[key] = v
    sym = {"eq": "=", "gte": ">=", "lte": "<="}[op]
    if field == "duration" and op == "eq":  # "4 minutes" means 4:00 to 4:59
        params[key + "b"] = v + 1
        return f"({col} >= :{key} AND {col} < :{key}b)"
    return f"{col} {sym} :{key}"


_ORDER = {
    "random": "RANDOM()",
    "added": "t.added_at DESC, t.id DESC",
    "plays": f"{_PLAYS} DESC, t.title",
    "recent": f"COALESCE({_LAST}, 0) DESC, t.title",
    "title": "t.title COLLATE NOCASE, t.id",
    "artist": "COALESCE(t.artist_credit, a.name) COLLATE NOCASE, al.year, al.title, t.disc_no, t.track_no",
    "year": "COALESCE(t.year, al.year, 9999), al.title, t.disc_no, t.track_no",
    "year_desc": "COALESCE(t.year, al.year, 0) DESC, al.title, t.disc_no, t.track_no",
}


def track_ids(conn, rules: dict, user_id: int, seed: int | None = None) -> list[int]:
    """Ids of the songs the rules pick, in the playlist's order."""
    rules = clean(rules)
    params: dict = {"uid": user_id}
    parts = [_condition(c, params, i) for i, c in enumerate(rules["conditions"])]
    where = (" OR " if rules["match"] == "any" else " AND ").join(f"({p})" for p in parts)
    order = _ORDER[rules["sort"]]
    if rules["sort"] == "random":
        # Stable for a day (so the list doesn't reshuffle every time it's opened), new order tomorrow.
        params["seed"] = seed if seed is not None else int(time.time() // 86400)
        order = "((t.id * 1103515245 + :seed * 12345) % 2147483647)"
    sql = (f"SELECT t.id FROM tracks t JOIN artists a ON a.id=t.artist_id JOIN albums al ON al.id=t.album_id "
           f"LEFT JOIN likes l ON l.track_id=t.id AND l.user_id=:uid WHERE {where} ORDER BY {order}")
    if rules["limit"]:
        sql += f" LIMIT {int(rules['limit'])}"
    return [r[0] for r in conn.execute(sql, params)]


def load(row) -> dict | None:
    raw = row["rules"] if row is not None and "rules" in row.keys() else None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def describe() -> dict:
    """What the rule editor offers."""
    return {"fields": [{"key": k, "kind": kind, "label": label, "ops": OPS[kind]} for k, (kind, label) in FIELDS.items()],
            "sorts": SORTS, "max_limit": MAX_LIMIT}
