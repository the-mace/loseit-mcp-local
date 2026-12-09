import base64
import json
import struct
from datetime import date, datetime

import httpx
import pytest

import auth
import db
import loseit_api as api
from loseit_api import FOOD, WEIGHT, DAY, GOAL_VALUE, NOTE

WATER_GOAL = bytes.fromhex("0a0b0c0d0e0f0001")
OTHER_GOAL = bytes.fromhex("0a0b0c0d0e0f0002")


def _vi(n):
    return api._varint(n)


def msg(*fields):
    """Encode (field, value) pairs: int -> varint, float -> double,
    bytes/str -> length-delimited."""
    out = b""
    for f, v in fields:
        if isinstance(v, bool) or isinstance(v, int):
            out += _vi(f << 3) + _vi(v)
        elif isinstance(v, float):
            out += _vi(f << 3 | 1) + struct.pack("<d", v)
        else:
            v = v.encode() if isinstance(v, str) else v
            out += _vi(f << 3 | 2) + _vi(len(v)) + v
    return out


def nutrient(name, value):
    return (13, msg((1, name), (2, value)))


def food(day, meal, order, name, qty, singular, plural, kcal, uid, deleted=0, protein=0.0, brand=""):
    return msg(
        (2, msg((1, 1), (2, day), (3, meal), (4, order), (5, uid), (6, deleted), (8, 1))),
        (3, msg((2, name), (5, brand))),
        (4, msg(
            (1, msg((1, f"{qty} {plural}"), (2, 1.0), (3, float(qty)), (4, msg((1, 1), (2, singular), (3, plural))))),
            (2, msg(nutrient("energy", kcal), nutrient("protein", protein), nutrient("fat", 1.25))),
        )),
    )


def totals(day, budget, eaten, exercise):
    return msg((1, day), (2, msg((1, budget))), (3, eaten), (4, exercise), (5, 1))


def goal_value(uid, goal, day, value, modified, deleted=0):
    return msg((1, uid), (2, goal), (3, day), (4, value), (7, deleted), (8, modified))


def bundle(*records):
    return msg((3, b"".join(msg((kind, raw)) for kind, raw in records)), (5, 123))


D = api.day_number(date(2026, 12, 6))


def test_day_numbers_use_loseit_epoch():
    assert api.day_date(9471) == date(2026, 12, 6)
    assert api.day_number(date(2026, 12, 8)) == 9473


def test_parse_decodes_varint_double_and_nested():
    m = api.parse(msg((1, 300), (2, 1.5), (3, msg((1, "x")))))
    assert m[1] == [300] and m[2] == [1.5]
    assert api.parse(m[3][0])[1] == [b"x"]


def test_food_row_maps_meal_units_and_nutrients():
    row = api.food_row(api.parse(food(D, 2, 1, " Grilled Fish ", 3, "Piece", "Pieces", 150.0, b"u1", brand="Acme")))
    assert row["meal"] == "Dinner"
    assert row["name"] == "Grilled Fish" and row["brand"] == "Acme"
    assert (row["quantity"], row["units"]) == (3.0, "Pieces")
    assert row["calories"] == 150.0 and row["nutrients"]["fat"] == 1.25


def test_food_row_singular_unit_for_fraction_and_deleted_is_none():
    row = api.food_row(api.parse(food(D, 0, 1, "Carrots", 0.5, "Cup", "Cups", 92.0, b"u1")))
    assert row["units"] == "Cup"
    assert api.food_row(api.parse(food(D, 0, 1, "Gone", 1, "Each", "Each", 9.0, b"u2", deleted=1))) is None


def test_round_half_up_like_loseit():
    assert api._round(382.5, 0) == 383
    assert api._round(146.625) == 146.6


def test_build_day_summary_food_water_and_weight():
    records = {
        FOOD: [
            api.parse(food(D, 3, 1, "Ice Cream", 1, "Each", "Each", 398.0, b"a", protein=7.0)),
            api.parse(food(D, 0, 2, "Oatmeal", 1, "Serving", "Servings", 367.3, b"b", protein=12.5)),
            api.parse(food(D, 0, 1, "Coffee", 2, "Serving", "Servings", 133.2, b"c")),
            api.parse(food(D, 3, 2, "Dropped", 1, "Each", "Each", 380.0, b"d", deleted=1)),
        ],
        DAY: [api.parse(totals(D, 2000.4, 898.0, 171.0))],
        WEIGHT: [api.parse(msg((1, D), (2, 180.2), (4, 1), (5, 0)))],
        GOAL_VALUE: [
            api.parse(goal_value(b"w1", WATER_GOAL, D, 16.0, modified=1)),
            api.parse(goal_value(b"w2", WATER_GOAL, D, 24.0, modified=2)),
            api.parse(goal_value(b"w3", WATER_GOAL, D, 99.0, modified=3, deleted=1)),
            api.parse(goal_value(b"p1", OTHER_GOAL, D, 146.6, modified=4)),
        ],
        NOTE: [api.parse(msg((1, b"n1"), (3, "Travel day"), (4, D), (5, 0)))],
    }
    built = api.build_day(records, WATER_GOAL.hex())
    assert [r["name"] for r in built["food"]] == ["Coffee", "Oatmeal", "Ice Cream"]
    assert built["food"][0]["calories"] == 133
    s = built["summary"]
    assert s["calorie_budget"] == 2000 and s["calories_eaten"] == 898.0
    assert s["calories_remaining_before_exercise"] == 1102
    assert s["calories_remaining_after_exercise"] == 1273
    assert s["protein_g"] == 19.5 and s["notes"] == "Travel day"
    assert built["weight"] == 180.2 and built["water"] == 24.0


def test_build_day_without_totals_has_no_summary():
    assert api.build_day({}, None) == {"summary": None, "food": [], "weight": None, "water": None}


def _jwt(exp, sub="42"):
    def part(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{part({'alg': 'none'})}.{part({'exp': exp, 'sub': sub})}.sig"


def test_access_token_skips_refresh_while_valid(tmp_path, monkeypatch):
    path = tmp_path / "tokens.json"
    auth.save_tokens({"device_id": "D", "access_token": _jwt(10 * 86400), "refresh_token": "r"}, path)
    monkeypatch.setattr(auth, "refresh_session", lambda *a, **k: pytest.fail("refreshed"))
    assert api.access_token(tmp_path / "state.json", path, now=0)["refresh_token"] == "r"


def test_access_token_keeps_unexpired_token_when_refresh_is_rate_limited(tmp_path, monkeypatch):
    path = tmp_path / "tokens.json"
    token = _jwt(86400)
    auth.save_tokens({"device_id": "D", "access_token": token, "refresh_token": "r"}, path)

    def limited(*a, **k):
        raise auth.AuthError("LoseIt refresh_token login failed (HTTP 429).")

    monkeypatch.setattr(auth, "refresh_session", limited)
    assert api.access_token(tmp_path / "state.json", path, now=0)["access_token"] == token


def test_access_token_expired_and_refresh_fails_raises(tmp_path, monkeypatch):
    path = tmp_path / "tokens.json"
    auth.save_tokens({"device_id": "D", "access_token": _jwt(10), "refresh_token": "r"}, path)
    monkeypatch.setattr(auth, "refresh_session", lambda *a, **k: (_ for _ in ()).throw(auth.AuthError("no")))
    with pytest.raises(api.ApiError):
        api.access_token(tmp_path / "state.json", path, now=100)


def _client(bodies, seen):
    def handler(request):
        seen.append(api.parse(request.content))
        assert request.headers["Authorization"].startswith("Bearer ")
        return httpx.Response(200, content=bodies.pop(0))
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_sync_bootstraps_mirror_then_pulls_incrementally(tmp_db, monkeypatch):
    monkeypatch.setattr(api, "access_token", lambda *a, **k: {"device_id": "D", "access_token": _jwt(10**10, "12345")})
    today = date(2026, 12, 8)
    d6, d7 = api.day_number(date(2026, 12, 6)), api.day_number(date(2026, 12, 7))
    for day in ("2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"):
        db.upsert_water(day, 40.0)
    water = [
        (GOAL_VALUE, goal_value(f"w{d}".encode(), WATER_GOAL, api.day_number(date.fromisoformat(d)), 40.0, 1))
        for d in ("2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04")
    ]
    first = bundle(
        (FOOD, food(d6, 0, 1, "Oatmeal", 1, "Serving", "Servings", 367.0, b"f1")),
        (DAY, totals(d6, 2000.0, 367.0, 0.0)),
        (GOAL_VALUE, goal_value(b"w6", WATER_GOAL, d6, 24.0, 1)),
        *water,
    )
    second = bundle(
        (FOOD, food(d6, 0, 1, "Oatmeal", 1, "Serving", "Servings", 367.0, b"f1", deleted=1)),
        (DAY, totals(d6, 2000.0, 0.0, 0.0)),
        (DAY, totals(d7, 2000.0, 0.0, 0.0)),
    )
    seen = []
    client = _client([first, second], seen)

    assert api.sync(date(2026, 12, 6), today=today, client=client) == ["2026-12-07"]
    assert seen[0][4] == [12345]
    assert seen[0][2][0] == int(datetime(2025, 12, 8).timestamp() * 1000)
    assert [r["name"] for r in db.query_food_log("2026-12-06", "2026-12-06")] == ["Oatmeal"]
    assert db.query_water_log("2026-12-06", "2026-12-06")[0]["fluid_ounces"] == 24.0

    assert api.sync(date(2026, 12, 6), today=today, client=client) == []
    assert seen[1][2][0] < int(datetime.now().timestamp() * 1000)
    assert seen[1][2][0] > seen[0][2][0]
    assert db.query_food_log("2026-12-06", "2026-12-06") == []
    assert db.query_daily_summary("2026-12-07", "2026-12-07")[0]["calorie_budget"] == 2000.0


def test_detect_water_goal_needs_matching_history(tmp_db):
    conn = api._conn()
    days = [date(2026, 12, d) for d in range(1, 9)]
    for i, d in enumerate(days):
        db.upsert_water(d.isoformat(), 40.0 + i)
        n = api.day_number(d)
        api.store_bundle(conn, bundle(
            (GOAL_VALUE, goal_value(f"w{i}".encode(), WATER_GOAL, n, 40.0 + i, 1)),
            (GOAL_VALUE, goal_value(f"p{i}".encode(), OTHER_GOAL, n, 100.0, 1)),
        ))
        conn.commit()
    assert api.detect_water_goal(conn) == WATER_GOAL.hex()
    conn.execute("DELETE FROM api_record WHERE id LIKE ?", (b"w".hex() + "%",))
    assert api.detect_water_goal(conn) is None
