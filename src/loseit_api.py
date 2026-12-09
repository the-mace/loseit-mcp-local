"""Read LoseIt data from the mobile app's sync API instead of the web app.

LoseIt closes its web app on 2026-12-16. The iOS app keeps a local copy
of the account and syncs it through one endpoint: POST a protobuf
"transaction bundle" holding {2: since_ms, 4: user_id} to
gateway.loseit.com/user/loseItTransactionBundle and the reply carries every
record *changed* since that time (not every record *for* a day). Field
numbers below were mapped from a mitmproxy capture of the app (2026-12-09)
and checked against days the web scraper had stored.

Because a pull returns changes, not days, each record is kept in a local
mirror (`api_record`) and the daily tables are rebuilt from it. A day is only
rebuilt once the mirror covers it fully: the first sync pulls a year back
and marks where coverage starts (`complete_from`). The server refuses a
pull from 1970 with HTTP 409, so goal definitions (created years ago) never
arrive; the water goal is found by matching values against stored water.
"""
import base64
import json
import math
import sqlite3
import struct
import sys
import time
from datetime import date, datetime, timedelta

import httpx

import auth
import db

GATEWAY_URL = "https://gateway.loseit.com/user/loseItTransactionBundle"
LOSEIT_EPOCH = date(2000, 12, 31)
BOOTSTRAP_DAYS = 365
# Re-pull an hour before the last request so a record saved while it was
# in flight is not skipped; upserts make the overlap harmless.
OVERLAP_MS = 3600 * 1000
REFRESH_WITHIN_S = 2 * 86400

FOOD, WEIGHT, DAY, GOAL_VALUE, NOTE = 7, 6, 12, 18, 20
MEALS = {0: "Breakfast", 1: "Lunch", 2: "Dinner", 3: "Snacks"}
NUTRIENTS = {
    "protein": "protein_g",
    "carbohydrate": "carbs_g",
    "fat": "fat_g",
    "saturated_fat": "sat_fat_g",
    "fiber": "fiber_g",
    "sugar": "sugars_g",
    "sodium": "sodium_mg",
    "cholesterol": "cholesterol_mg",
}

_MIRROR_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_record (
    kind INTEGER NOT NULL,
    id TEXT NOT NULL,
    day INTEGER NOT NULL,
    data BLOB NOT NULL,
    PRIMARY KEY (kind, id)
);
CREATE INDEX IF NOT EXISTS api_record_day ON api_record(day, kind);
CREATE TABLE IF NOT EXISTS api_sync (key TEXT PRIMARY KEY, value TEXT);
"""


class ApiError(RuntimeError):
    pass


def parse(buf: bytes) -> dict[int, list]:
    """Decode one protobuf message into {field: [values]}.

    Varints come back as int, fixed64 as float (LoseIt only uses doubles),
    length-delimited fields as bytes: the caller knows which are nested
    messages and parses those again.
    """
    out: dict[int, list] = {}
    i, n = 0, len(buf)

    def varint():
        nonlocal i
        shift = value = 0
        while True:
            if i >= n:
                raise ValueError("truncated varint")
            b = buf[i]
            i += 1
            value |= (b & 0x7F) << shift
            shift += 7
            if b < 0x80:
                return value

    while i < n:
        key = varint()
        field, wire = key >> 3, key & 7
        if wire == 0:
            value = varint()
        elif wire == 1:
            value = struct.unpack_from("<d", buf, i)[0]
            i += 8
        elif wire == 2:
            length = varint()
            if i + length > n:
                raise ValueError("truncated field")
            value = buf[i : i + length]
            i += length
        elif wire == 5:
            value = struct.unpack_from("<f", buf, i)[0]
            i += 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
        out.setdefault(field, []).append(value)
    return out


def _first(msg: dict, field: int, default=None):
    values = msg.get(field)
    return values[0] if values else default


def _sub(msg: dict, field: int) -> dict:
    raw = _first(msg, field)
    return parse(raw) if raw else {}


def _text(msg: dict, field: int) -> str | None:
    raw = _first(msg, field)
    return raw.decode("utf-8", "replace").strip() or None if raw else None


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def day_number(d: date) -> int:
    return (d - LOSEIT_EPOCH).days


def day_date(n: int) -> date:
    return LOSEIT_EPOCH + timedelta(days=n)


def record_key(kind: int, rec: dict) -> tuple[str, int] | None:
    """(id, day number) for the record kinds we keep, else None."""
    if kind == FOOD:
        entry = _sub(rec, 2)
        return _first(entry, 5, b"").hex(), _first(entry, 2)
    if kind in (WEIGHT, DAY):
        day = _first(rec, 1)
        return str(day), day
    if kind == GOAL_VALUE:
        return _first(rec, 1, b"").hex(), _first(rec, 3)
    if kind == NOTE:
        return _first(rec, 1, b"").hex(), _first(rec, 4)
    return None


def records_from_bundle(bundle: bytes):
    """Yield (kind, id, day, raw) for each kept record, in server order."""
    top = parse(bundle)
    for raw_list in top.get(3, []):
        for kind, raws in parse(raw_list).items():
            for raw in raws:
                if not isinstance(raw, bytes):
                    continue
                key = record_key(kind, parse(raw))
                if key and key[0] and key[1] is not None:
                    yield kind, key[0], key[1], raw


def food_row(rec: dict) -> dict | None:
    """food_log row for a food entry record, or None when it is deleted."""
    entry, food, serving = _sub(rec, 2), _sub(rec, 3), _sub(rec, 4)
    if _first(entry, 6, 0):
        return None
    amount = _sub(serving, 1)
    unit = _sub(amount, 4)
    quantity = _first(amount, 3)
    singular, plural = _text(unit, 2), _text(unit, 3)
    units = plural if quantity is not None and quantity > 1 and plural else singular
    nutrients = {
        _text(n, 1): _first(n, 2)
        for n in (parse(raw) for raw in _sub(serving, 2).get(13, []))
    }
    return {
        "meal": MEALS.get(_first(entry, 3), f"Meal {_first(entry, 3)}"),
        "order": _first(entry, 4, 0),
        "name": _text(food, 2),
        "brand": _text(food, 5),
        "quantity": quantity,
        "units": units,
        "calories": nutrients.get("energy"),
        "nutrients": nutrients,
    }


def _round(value, places=1):
    """Round half up, as LoseIt displays it (round() would give 382 for 382.5)."""
    if value is None:
        return None
    scale = 10**places
    return math.floor(value * scale + 0.5) / scale


def build_day(records: dict[int, list[dict]], water_goal: str | None) -> dict:
    """Turn one day's mirrored records into the rows the tables store.

    `records` maps kind -> parsed records for the day. Returns
    {"summary", "food", "weight", "water", "notes"}; summary is None when
    LoseIt has no daily-totals record for the day.
    """
    foods = [r for r in (food_row(rec) for rec in records.get(FOOD, [])) if r]
    meal_order = {name: i for i, name in enumerate(MEALS.values())}
    foods.sort(key=lambda r: (meal_order.get(r["meal"], 99), r["order"]))
    food_rows = [
        {
            "meal": f["meal"],
            "name": f["name"],
            "brand": f["brand"],
            "quantity": f["quantity"],
            "units": f["units"],
            "calories": _round(f["calories"], 0),
            "protein_g": _round(f["nutrients"].get("protein")),
            "carbs_g": _round(f["nutrients"].get("carbohydrate")),
            "fat_g": _round(f["nutrients"].get("fat")),
        }
        for f in foods
    ]

    notes = [
        _text(rec, 3)
        for rec in records.get(NOTE, [])
        # Field 5 was 0 on every note seen; treat anything else as deleted.
        if not _first(rec, 5, 0) and _text(rec, 3)
    ]

    summary = None
    if records.get(DAY):
        totals = records[DAY][-1]
        budget = _round(_first(_sub(totals, 2), 1), 0)
        eaten = _first(totals, 3, 0.0)
        exercise = _first(totals, 4, 0.0)
        summary = {
            "calorie_budget": budget,
            "calories_eaten": eaten,
            "exercise_calories_burned": exercise,
            "calories_remaining_before_exercise": budget - eaten,
            "calories_remaining_after_exercise": budget - eaten + exercise,
            "notes": "\n".join(notes) or None,
        }
        for name, col in NUTRIENTS.items():
            summary[col] = _round(sum(f["nutrients"].get(name) or 0 for f in foods))

    weight = None
    for rec in records.get(WEIGHT, []):
        # Field 5 was 0 on every weigh-in seen; treat anything else as deleted.
        weight = None if _first(rec, 5, 0) else _round(_first(rec, 2))

    water = None
    if water_goal:
        values = [
            rec for rec in records.get(GOAL_VALUE, [])
            if _first(rec, 2, b"").hex() == water_goal and not _first(rec, 7, 0)
        ]
        if values:
            latest = max(values, key=lambda r: _first(r, 8, 0))
            water = _first(latest, 4)

    return {"summary": summary, "food": food_rows, "weight": weight, "water": water}


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(db.DB_PATH)
    conn.executescript(_MIRROR_SCHEMA)
    return conn


def _get_state(conn, key):
    row = conn.execute("SELECT value FROM api_sync WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _set_state(conn, key, value):
    conn.execute(
        "INSERT INTO api_sync (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def _token_claims(token: str) -> dict:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def access_token(state_path, tokens_path=auth.TOKENS_PATH, now: float | None = None) -> dict:
    """Saved tokens with an access token good for at least two more days.

    Refreshes only when the token is close to expiry. LoseIt rate-limits the
    refresh endpoint (HTTP 429 after a handful of calls), so a failed refresh
    keeps using a token that has not expired yet.
    """
    now = time.time() if now is None else now
    tokens = auth.load_tokens(tokens_path)
    if not tokens or not tokens.get("access_token"):
        raise ApiError(f"No saved LoseIt tokens. {auth.LOGIN_HINT}")
    exp = _token_claims(tokens["access_token"]).get("exp", 0)
    if exp - now > REFRESH_WITHIN_S:
        return tokens
    try:
        auth.refresh_session(state_path, tokens_path)
        return auth.load_tokens(tokens_path)
    except (auth.AuthError, httpx.HTTPError) as exc:
        if exp > now:
            print(f"Couldn't refresh the LoseIt token ({exc}); using the saved one.")
            return tokens
        raise ApiError(f"LoseIt token expired and refresh failed: {exc} {auth.LOGIN_HINT}") from exc


def pull(tokens: dict, since_ms: int, client: httpx.Client | None = None) -> bytes:
    user_id = int(_token_claims(tokens["access_token"])["sub"])
    body = b"\x10" + _varint(since_ms) + b"\x20" + _varint(user_id)
    headers = auth._headers(tokens["device_id"]) | {
        "Authorization": f"Bearer {tokens['access_token']}",
        "Content-Type": "application/octet-stream",
    }
    owns = client is None
    client = client or httpx.Client(timeout=120)
    try:
        resp = client.post(GATEWAY_URL, content=body, headers=headers)
    finally:
        if owns:
            client.close()
    if resp.status_code != 200:
        raise ApiError(f"LoseIt sync pull failed (HTTP {resp.status_code}).")
    return resp.content


def store_bundle(conn, bundle: bytes) -> set[int]:
    """Upsert the bundle's records into the mirror; return the days touched."""
    days = set()
    for kind, rid, day, raw in records_from_bundle(bundle):
        conn.execute(
            "INSERT INTO api_record (kind, id, day, data) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(kind, id) DO UPDATE SET day = excluded.day, data = excluded.data",
            (kind, rid, day, raw),
        )
        days.add(day)
    return days


def detect_water_goal(conn) -> str | None:
    """The goal whose daily values match the stored water_log, if one does.

    Goal definitions are older than any pull the server allows, so the water
    goal is identified by its values: at least 7 overlapping days and 90% of
    them equal to what the web scraper stored.
    """
    water = dict(conn.execute("SELECT date, fluid_ounces FROM water_log"))
    stats: dict[str, list[int]] = {}
    for day, raw in conn.execute(
        "SELECT day, data FROM api_record WHERE kind = ?", (GOAL_VALUE,)
    ):
        rec = parse(raw)
        stored = water.get(day_date(day).isoformat())
        if stored is None or _first(rec, 7, 0):
            continue
        s = stats.setdefault(_first(rec, 2, b"").hex(), [0, 0])
        s[0] += _first(rec, 4) == stored
        s[1] += 1
    best = max(stats.items(), key=lambda kv: kv[1][0], default=None)
    if best and best[1][1] >= 7 and best[1][0] >= 0.9 * best[1][1]:
        return best[0]
    return None


def day_records(conn, day: int) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for kind, raw in conn.execute(
        "SELECT kind, data FROM api_record WHERE day = ? ORDER BY rowid", (day,)
    ):
        out.setdefault(kind, []).append(parse(raw))
    return out


def write_day(d: date, built: dict) -> None:
    iso = d.isoformat()
    if built["summary"] is not None:
        db.upsert_daily_summary({"date": iso, **built["summary"]})
        db.replace_food_log(iso, built["food"])
    if built["weight"] is not None:
        db.upsert_weight(iso, built["weight"], "lb")
    if built["water"] is not None:
        db.upsert_water(iso, built["water"])


def sync(since: date, today: date | None = None, client: httpx.Client | None = None) -> list[str]:
    """Pull changes, then rebuild every covered day from `since` through
    yesterday plus any older covered day that changed. Returns the dates
    with no daily-totals record (nothing logged, or not synced yet)."""
    from scraper import STATE_PATH

    today = today or date.today()
    tokens = access_token(STATE_PATH)
    conn = _conn()
    try:
        last = _get_state(conn, "since_ms")
        if last is None:
            start = today - timedelta(days=BOOTSTRAP_DAYS)
            since_ms = int(datetime.combine(start, datetime.min.time()).timestamp() * 1000)
            # Entries are logged on or after their day, so a day is fully
            # mirrored once the pull starts before it.
            _set_state(conn, "complete_from", day_number(start) + 1)
            print(f"First sync: pulling LoseIt changes since {start.isoformat()}.")
        else:
            since_ms = int(last) - OVERLAP_MS
        requested_at = int(time.time() * 1000)
        changed = store_bundle(conn, pull(tokens, since_ms, client))
        _set_state(conn, "since_ms", requested_at)

        water_goal = _get_state(conn, "water_goal") or detect_water_goal(conn)
        if water_goal:
            _set_state(conn, "water_goal", water_goal)
        else:
            print("Couldn't identify LoseIt's water goal yet; water was not updated.")
        conn.commit()

        complete_from = int(_get_state(conn, "complete_from"))
        wanted = set(range(day_number(since), day_number(today)))
        days = sorted(d for d in wanted | changed if complete_from <= d < day_number(today))
        missing = []
        for n in days:
            d = day_date(n)
            built = build_day(day_records(conn, n), water_goal)
            write_day(d, built)
            if built["summary"] is None and n in wanted:
                missing.append(d.isoformat())
        print(f"Synced {len(days)} day(s) from the LoseIt app API.")
        return missing
    finally:
        conn.close()


def run(since: date) -> None:
    db.init_db()
    try:
        missing = sync(since)
    except (ApiError, httpx.HTTPError) as exc:
        print(f"LoseIt API sync failed: {exc}")
        sys.exit(1)
    if missing:
        print(f"LoseIt has no daily totals for {', '.join(missing)}; nothing logged, or not synced yet.")
        sys.exit(2)
    print("Done.")
