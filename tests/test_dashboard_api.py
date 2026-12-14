"""Tests for the dashboard API handler's request parsing.

The handler itself needs AWS, so only the pure request helpers and the
multi-day trimming are tested here.
"""

from typing import Any

from lambda_handlers import dashboard_api


def test_a_single_day_is_a_one_element_list():
    assert dashboard_api._day_list("2026-11-16", 1) == ["2026-11-16"]


def test_days_go_backwards_from_the_anchor_newest_first():
    assert dashboard_api._day_list("2026-11-16", 3) == [
        "2026-11-16",
        "2026-11-15",
        "2026-11-14",
    ]


def test_days_cross_a_month_boundary():
    assert dashboard_api._day_list("2026-12-01", 2) == ["2026-12-01", "2026-11-30"]


def test_days_default_to_one_when_missing():
    assert dashboard_api._parse_days(None) == 1
    assert dashboard_api._parse_days("") == 1


def test_days_are_clamped_to_the_cap():
    assert dashboard_api._parse_days("0") == 1
    assert dashboard_api._parse_days("-5") == 1
    assert dashboard_api._parse_days(str(dashboard_api.MAX_DAYS + 1)) == dashboard_api.MAX_DAYS


def test_a_malformed_days_value_falls_back_to_one():
    assert dashboard_api._parse_days("abc") == 1


def test_a_past_days_results_are_cached(monkeypatch):
    calls: list[str] = []

    def fake_fetch(day: str) -> list[dict[str, Any]]:
        calls.append(day)
        return [{"away_team": {"abbreviation": "phi"}}]

    monkeypatch.setattr("src.analysis.exporter.fetch_results", fake_fetch)
    dashboard_api._cached_results.cache_clear()

    first = dashboard_api._cached_results("2026-11-10")
    second = dashboard_api._cached_results("2026-11-10")

    assert first == second
    assert calls == ["2026-11-10"]
    dashboard_api._cached_results.cache_clear()
