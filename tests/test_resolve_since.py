"""Catch-up start date for `scraper.py run`."""
from datetime import date

import db
from scraper import resolve_since


def _summary(day: str) -> dict:
    return {
        "date": day,
        "calorie_budget": 2000,
        "calories_eaten": 1500,
        "exercise_calories_burned": 0,
        "calories_remaining_before_exercise": 500,
        "calories_remaining_after_exercise": 500,
        "protein_g": 100,
        "carbs_g": 150,
        "fat_g": 50,
        "notes": None,
    }


def test_resolve_since_explicit_overrides_db(tmp_db):
    db.upsert_daily_summary(_summary("2026-07-26"))
    assert resolve_since("2026-08-01", today=date(2026, 9, 21)) == date(2026, 8, 1)


def test_resolve_since_defaults_to_last_stored_day(tmp_db):
    db.upsert_daily_summary(_summary("2026-07-10"))
    db.upsert_daily_summary(_summary("2026-07-26"))
    assert resolve_since(None, today=date(2026, 9, 21)) == date(2026, 7, 26)


def test_resolve_since_empty_db_looks_back_seven_days(tmp_db):
    assert resolve_since(None, today=date(2026, 9, 21)) == date(2026, 9, 14)
