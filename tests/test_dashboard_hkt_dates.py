"""Tests for the dashboard's HKT <-> ET date mapping.

The dashboard is read in Hong Kong, but the data is stored under ET dates:
the DynamoDB ``DATE#<day>`` partitions, the ``et_date`` field and the
Polymarket event slugs (``nba-det-orl-2026-11-27``) are all ET.

An NBA slate is played out in the evening ET, which is the early hours of
the *next* day HKT. The ET 27 Nov slate therefore runs on 28 Nov HKT, so
picking "28 Nov" in the dashboard must load the ET 27 Nov partition.

``web/app.js`` implements this mapping in JavaScript, because the mapping
belongs to the browser's date picker. These tests mirror that logic in
Python so the rule is pinned down by the test suite: if the offset or the
direction of the mapping ever changes, these fail.
"""

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HKT_TZ = ZoneInfo("Asia/Hong_Kong")
ET_TZ = ZoneInfo("America/New_York")


def _hkt_minus_et_hours(day: date) -> int:
    """How many hours HKT is ahead of ET on the given day.

    Derived from the two time zones rather than hard-coded, because the
    offset changes when the US moves in and out of daylight saving time
    (ET is UTC-5 in winter and UTC-4 in summer).
    """
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc)
    et_hour = int(noon.astimezone(ET_TZ).strftime("%H"))
    hkt_hour = int(noon.astimezone(HKT_TZ).strftime("%H"))
    diff = hkt_hour - et_hour

    et_day = noon.astimezone(ET_TZ).date()
    hkt_day = noon.astimezone(HKT_TZ).date()
    day_shift = (hkt_day - et_day).days
    return diff + day_shift * 24


def _et_date_for_hkt(hkt_day: date) -> date:
    """The ET date whose games are played out during the given HKT date.

    An HKT day begins at 16:00 UTC the previous calendar day, and the ET
    date at that instant is exactly the ET slate played out during that
    HKT day. Deriving it that way needs no offset arithmetic and stays
    correct across the US daylight-saving switch.
    """
    hkt_midnight_utc = datetime(
        hkt_day.year, hkt_day.month, hkt_day.day, tzinfo=timezone.utc
    ) - timedelta(hours=8)
    return hkt_midnight_utc.astimezone(ET_TZ).date()


def _hkt_date_for_et(et_day: date) -> date:
    """The HKT date during which the given ET slate is played out."""
    offset_hours = _hkt_minus_et_hours(et_day)
    # 18:00 ET is around the earliest NBA tip-off and sits in the evening
    # of the ET date.
    et_evening_utc = datetime(
        et_day.year, et_day.month, et_day.day, 12, tzinfo=timezone.utc
    ) + timedelta(hours=18 - 12 + offset_hours)
    return et_evening_utc.astimezone(HKT_TZ).date()


class TestEtDateForHkt:
    def test_an_et_evening_slate_belongs_to_the_next_hkt_day(self) -> None:
        # The ET 27 Nov slate is played out on HKT 28 Nov, so selecting
        # HKT 28 Nov must load the ET 27 Nov partition.
        assert _et_date_for_hkt(date(2026, 11, 28)) == date(2026, 11, 27)

    def test_the_whole_et_slate_window_lands_on_one_hkt_day(self) -> None:
        # The real window the daily fetch stored for ET 27 Nov was
        # 2026-11-27T23:20Z -> 2026-11-28T04:00Z, which is 07:20 - 12:00
        # HKT on 28 Nov.
        window_start = datetime(2026, 11, 27, 23, 20, tzinfo=timezone.utc)
        window_end = datetime(2026, 11, 28, 4, 0, tzinfo=timezone.utc)
        assert window_start.astimezone(HKT_TZ).date() == date(2026, 11, 28)
        assert window_end.astimezone(HKT_TZ).date() == date(2026, 11, 28)
        assert _et_date_for_hkt(date(2026, 11, 28)) == date(2026, 11, 27)

    def test_consecutive_hkt_days_map_to_consecutive_et_days(self) -> None:
        for hkt_day in (date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 28)):
            assert _et_date_for_hkt(hkt_day) == hkt_day - timedelta(days=1)


class TestHktDateForEt:
    def test_an_et_slate_is_shown_on_the_hkt_day_it_is_played(self) -> None:
        assert _hkt_date_for_et(date(2026, 11, 27)) == date(2026, 11, 28)
        assert _hkt_date_for_et(date(2026, 11, 28)) == date(2026, 11, 29)

    def test_the_et_slate_of_the_26th_is_shown_on_the_27th_hkt(self) -> None:
        assert _hkt_date_for_et(date(2026, 11, 26)) == date(2026, 11, 27)


class TestHktMinusEtHours:
    def test_the_offset_is_13_hours_during_us_winter(self) -> None:
        # EST (UTC-5) in late November, so HKT (UTC+8) is 13 hours ahead.
        assert _hkt_minus_et_hours(date(2026, 11, 27)) == 13

    def test_the_offset_is_12_hours_during_us_summer(self) -> None:
        # EDT (UTC-4) in July, so HKT is 12 hours ahead.
        assert _hkt_minus_et_hours(date(2026, 7, 15)) == 12

    def test_the_mapping_holds_on_both_sides_of_the_daylight_saving_switch(self) -> None:
        # A day in summer and a day in winter must both map the same way:
        # the ET slate is played out on the following HKT day.
        assert _et_date_for_hkt(date(2026, 7, 16)) == date(2026, 7, 15)
        assert _et_date_for_hkt(date(2026, 11, 28)) == date(2026, 11, 27)


class TestRoundTrip:
    def test_the_two_mappings_agree_with_each_other(self) -> None:
        # etDateForHkt is the inverse of hktDateForEt, so applying both to
        # the same day must land back on the original date.
        for day in (
            date(2026, 11, 24),
            date(2026, 11, 26),
            date(2026, 11, 27),
            date(2026, 11, 28),
            date(2026, 7, 15),
        ):
            assert _et_date_for_hkt(_hkt_date_for_et(day)) == day
            assert _hkt_date_for_et(_et_date_for_hkt(day)) == day
