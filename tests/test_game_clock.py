"""Tests for the game-clock formatting helper.

The score feeds report the period and the clock separately, in a few
different shapes. The dashboard shows them as one label, e.g. "Q2 6:10",
so that a reader can tell a first-half trigger from a second-half one.
"""

from src.utils.game_clock import game_clock_label, game_clock_text, parse_clock, period_label


def test_the_clock_is_normalised_to_minutes_and_seconds():
    assert parse_clock("6:10") == "6:10"
    assert parse_clock("4:05") == "4:05"


def test_the_seconds_are_zero_padded():
    assert parse_clock("6:1") == "6:01"
    assert parse_clock("12:3") == "12:03"


def test_a_minutes_only_clock_gets_zero_seconds():
    assert parse_clock("6") == "6:00"


def test_a_dot_separator_is_accepted():
    # Some feeds spell the clock "6.10" rather than "6:10".
    assert parse_clock("6.10") == "6:10"


def test_a_trailing_marker_is_ignored():
    assert parse_clock("6:10 PM") == "6:10"


def test_a_missing_clock_is_none():
    assert parse_clock(None) is None
    assert parse_clock("") is None
    assert parse_clock("   ") is None


def test_an_unparseable_clock_is_none():
    assert parse_clock("abc") is None
    assert parse_clock("1:2:3:4") is None
    assert parse_clock("-5") is None


def test_the_period_maps_to_a_quarter_label():
    assert period_label(1) == "Q1"
    assert period_label(2) == "Q2"
    assert period_label(3) == "Q3"
    assert period_label(4) == "Q4"


def test_an_unknown_period_has_no_label():
    assert period_label(None) is None
    assert period_label("") is None
    assert period_label(9) is None


def test_the_period_and_the_clock_make_one_label():
    assert game_clock_label(2, "6:10") == "Q2 6:10"
    assert game_clock_label(1, "4:12") == "Q1 4:12"


def test_the_period_alone_is_shown_when_the_clock_is_missing():
    assert game_clock_label(2, None) == "Q2"


def test_the_clock_alone_is_shown_when_the_period_is_missing():
    assert game_clock_label(None, "6:10") == "6:10"


def test_nothing_known_gives_no_label():
    assert game_clock_label(None, None) is None


def test_the_text_form_falls_back_to_a_dash():
    # The dash matches the dashboard's convention for an empty cell.
    assert game_clock_text(None, None) == "-"
    assert game_clock_text(2, "6:10") == "Q2 6:10"
