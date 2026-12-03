"""Tests for the live score tracker.

The sports feed broadcasts every league, so the NBA filter and the
team-abbreviation join key are the parts worth pinning down.
"""

import time

from src.trade.score_tracker import ScoreTracker, period_from_elapsed


def test_nba_frames_are_tracked():
    tracker = ScoreTracker()
    score = tracker.apply_sports_frame(
        {
            "leagueAbbreviation": "nba",
            "awayTeam": "NYK",
            "homeTeam": "TOR",
            "awayScore": "55",
            "homeScore": "52",
            "period": "2",
            "clock": "3:21",
            "live": True,
            "ended": False,
        }
    )
    assert score is not None
    assert score.away_score == 55
    assert score.home_score == 52
    assert score.period == 2
    assert score.live is True


def test_other_leagues_are_ignored():
    tracker = ScoreTracker()
    assert (
        tracker.apply_sports_frame(
            {
                "leagueAbbreviation": "cs2",
                "awayTeam": "NAVI",
                "homeTeam": "FAZE",
                "awayScore": "10",
                "homeScore": "9",
            }
        )
        is None
    )
    assert tracker.all_scores() == []


def test_frames_without_teams_are_ignored():
    tracker = ScoreTracker()
    assert (
        tracker.apply_sports_frame({"leagueAbbreviation": "nba", "awayScore": "1"})
        is None
    )


def test_scores_are_looked_up_by_abbr_pair():
    tracker = ScoreTracker()
    tracker.apply_sports_frame(
        {
            "leagueAbbreviation": "nba",
            "awayTeam": "NYK",
            "homeTeam": "TOR",
            "awayScore": "55",
            "homeScore": "52",
            "period": "2",
        }
    )
    score = tracker.get("nyk", "tor")
    assert score is not None
    assert score.away_score == 55
    assert tracker.get("TOR", "NYK") is None


def test_rest_scores_are_merged_by_game_id():
    tracker = ScoreTracker()
    tracker.apply_sports_frame(
        {"leagueAbbreviation": "nba", "awayTeam": "NYK", "homeTeam": "TOR"}
    )
    updated = tracker.apply_rest_scores(
        {"nba-20261117-nyk-tor": {"away_score": 60, "home_score": 58, "source": "api_ninjas"}}
    )
    assert updated == 1
    score = tracker.get("nyk", "tor")
    assert score is not None
    assert score.away_score == 60
    assert score.source == "api_ninjas"


def test_rest_scores_for_unknown_games_are_ignored():
    tracker = ScoreTracker()
    assert tracker.apply_rest_scores({"nba-20261117-lal-bos": {}}) == 0


def test_rest_scores_match_a_tracked_game_id():
    """The REST scoreboard is keyed by the schedule game id, which differs
    from the Gamma game id, so the tracked games provide the join."""
    tracker = ScoreTracker()
    tracker.track_games(
        [
            {
                "game_id": "20024130",
                "away_abbr": "nyk",
                "home_abbr": "tor",
            }
        ]
    )
    updated = tracker.apply_rest_scores(
        {
            "20024130": {
                "away_score": 61,
                "home_score": 59,
                "period": 3,
                "source": "api_ninjas",
            }
        }
    )
    assert updated == 1
    score = tracker.get("nyk", "tor")
    assert score is not None
    assert score.away_score == 61
    assert score.period == 3


# --- the period fallback ----------------------------------------------------


def test_the_period_is_derived_from_the_tip_off_time():
    # The feeds are frequently silent (period=None, no clock). The period
    # is then derived from the time since tip-off, so the halftime cutoff
    # still has a signal to work with.
    tracker = ScoreTracker()
    tracker.track_games(
        [
            {
                "game_id": "20024130",
                "away_abbr": "nyk",
                "home_abbr": "tor",
                "start_ts": int(time.time()) - 5 * 60,
            }
        ]
    )

    assert tracker.period_for("nyk", "tor") == 1


def test_the_derived_period_moves_with_the_clock():
    tracker = ScoreTracker()
    tracker.track_games(
        [
            {
                "game_id": "20024130",
                "away_abbr": "nyk",
                "home_abbr": "tor",
                "start_ts": int(time.time()) - 30 * 60,
            }
        ]
    )

    # 30 minutes in is the second quarter - the third starts at 36.
    assert tracker.period_for("nyk", "tor") == 2


def test_the_feed_period_wins_over_the_derived_one():
    tracker = ScoreTracker()
    tracker.track_games(
        [
            {
                "game_id": "20024130",
                "away_abbr": "nyk",
                "home_abbr": "tor",
                "start_ts": int(time.time()) - 5 * 60,
            }
        ]
    )
    tracker.apply_sports_frame(
        {
            "leagueAbbreviation": "nba",
            "awayTeam": "NYK",
            "homeTeam": "TOR",
            "period": "2",
            "clock": "3:21",
            "live": True,
        }
    )

    # The feed says Q2 even though the clock would say Q1.
    assert tracker.period_for("nyk", "tor") == 2


def test_no_period_before_tipoff():
    tracker = ScoreTracker()
    tracker.track_games(
        [
            {
                "game_id": "20024130",
                "away_abbr": "nyk",
                "home_abbr": "tor",
                "start_ts": int(time.time()) + 60 * 60,
            }
        ]
    )

    assert tracker.period_for("nyk", "tor") is None


def test_no_period_for_an_untracked_game():
    tracker = ScoreTracker()

    assert tracker.period_for("nyk", "tor") is None


def test_the_period_boundaries_are_right():
    # A quarter is 12 minutes of clock, plus the break and the stoppages,
    # so the boundaries fall at 18, 36 and 54 minutes. The boundaries are
    # deliberately late: the estimate must never claim a game is in an
    # earlier period than it really is.
    assert period_from_elapsed(0) == 1
    assert period_from_elapsed(17.9) == 1
    assert period_from_elapsed(18) == 2
    assert period_from_elapsed(35.9) == 2
    assert period_from_elapsed(36) == 3
    assert period_from_elapsed(53.9) == 3
    assert period_from_elapsed(54) == 4
    assert period_from_elapsed(91) == 4


def test_the_period_derivation_needs_a_time():
    assert period_from_elapsed(None) is None
    assert period_from_elapsed(-5) is None

