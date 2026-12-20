from datetime import datetime

import pytest

import core.utils
from core.utils import parse_date

# Freeze "now" so keyword/relative dates don't flake across midnight ET.
NOW = datetime(2026, 5, 23, 23, 59, 59)


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    monkeypatch.setattr(core.utils, "et_now", lambda: NOW)


def test_parse_date_none_and_empty():
    assert parse_date(None) is None
    assert parse_date("") is None
    assert parse_date("   ") is None


def test_parse_date_keywords():
    assert parse_date("today") == "2026-05-23"
    assert parse_date("TODAY ") == "2026-05-23"
    assert parse_date("yesterday") == "2026-05-22"
    assert parse_date("tomorrow") == "2026-05-24"


def test_parse_date_relative_offsets():
    assert parse_date("+2") == "2026-05-25"
    assert parse_date("-5") == "2026-05-18"
    # Invalid relative offsets should return None
    assert parse_date("+invalid") is None
    assert parse_date("-") is None


def test_parse_date_absolute_formats():
    # Slash formatting
    assert parse_date("10/15/2025") == "2025-10-15"
    assert parse_date("04/07/26") == "2026-04-07"
    assert parse_date("5/9") == "2026-05-09"
    # Dash formatting
    assert parse_date("12-25-2024") == "2024-12-25"
    assert parse_date("1-1-30") == "2030-01-01"
    assert parse_date("08-14") == "2026-08-14"


def test_parse_date_invalid_formats():
    assert parse_date("not a date") is None
    assert parse_date("12/abc/2025") is None
    assert parse_date("12/31/abc") is None
    assert parse_date("12/") is None
