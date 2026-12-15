"""Tests for settling a trade against the game's final result.

The bot buys a team's moneyline token on a price collapse. What that trade
is worth is only known once the game is over, so the settlement rules are
pure functions and are tested directly.
"""

from typing import Any, Optional

from src.analysis.settlement import (
    LOSS,
    PENDING,
    WIN,
    match_result,
    settle_trade,
    team_abbreviation,
    team_role,
)


def _game(**overrides: Any) -> dict[str, Any]:
    game = {
        "slug": "nba-phi-bkn-2026-11-16",
        "away_team": "76ers",
        "home_team": "Nets",
        "away_abbr": "phi",
        "home_abbr": "bkn",
        "team_tokens": {
            "away": {"name": "76ers", "abbreviation": "phi", "token_id": "token-phi"},
            "home": {"name": "Nets", "abbreviation": "bkn", "token_id": "token-bkn"},
        },
    }
    game.update(overrides)
    return game


def _trade(**overrides: Any) -> dict[str, Any]:
    trade = {
        "slug": "nba-phi-bkn-2026-11-16",
        "team": "76ers",
        "buy_price": 0.34,
        "sell_price": 0.68,
        "filled_size": 5,
        "status": "filled",
    }
    trade.update(overrides)
    return trade


def _result(away_score: int, home_score: int) -> dict[str, Any]:
    return {
        "away_team": {"abbreviation": "phi"},
        "home_team": {"abbreviation": "bkn"},
        "away_score": away_score,
        "home_score": home_score,
        "status": "final",
    }


# --- matching ---------------------------------------------------------------


def test_match_result_finds_the_game_by_the_abbr_pair():
    results = [_result(100, 90)]
    assert match_result(_game(), results) is results[0]


def test_match_result_ignores_a_different_matchup():
    other = {
        "away_team": {"abbreviation": "lal"},
        "home_team": {"abbreviation": "bos"},
        "away_score": 100,
        "home_score": 90,
    }
    assert match_result(_game(), [other]) is None


def test_match_result_without_a_result_is_none():
    assert match_result(_game(), []) is None


# The two sources spell the same team differently, and a mismatch means a
# finished game shows no result at all.

def test_espn_abbreviations_still_match():
    # ESPN says "GS"/"MEM" for a Warriors @ Grizzlies game the bot stores
    # as "gsw"/"mem".
    game = _game(away_abbr="gsw", home_abbr="mem", away_team="Warriors", home_team="Grizzlies")
    espn = {
        "away_team": {"abbreviation": "GS"},
        "home_team": {"abbreviation": "MEM"},
        "away_score": 129,
        "home_score": 135,
        "status": "final",
    }
    assert match_result(game, [espn]) is espn


def test_utah_and_new_orleans_aliases_match():
    for poly_away, poly_home, espn_away, espn_home in (
        ("min", "uta", "MIN", "UTAH"),
        ("nop", "lal", "NO", "LAL"),
        ("nyk", "hou", "NY", "HOU"),
        ("was", "bos", "WSH", "BOS"),
        ("bkn", "det", "BKN", "DET"),
    ):
        game = _game(away_abbr=poly_away, home_abbr=poly_home)
        espn = {
            "away_team": {"abbreviation": espn_away},
            "home_team": {"abbreviation": espn_home},
            "away_score": 100,
            "home_score": 90,
            "status": "final",
        }
        assert match_result(game, [espn]) is espn, (poly_away, poly_home)


def test_the_alias_does_not_make_a_different_matchup_match():
    game = _game(away_abbr="gsw", home_abbr="mem")
    other = {
        "away_team": {"abbreviation": "GS"},
        "home_team": {"abbreviation": "LAL"},
        "away_score": 100,
        "home_score": 90,
    }
    assert match_result(game, [other]) is None


def test_team_role_resolves_an_alias_to_its_side():
    game = _game(away_abbr="min", home_abbr="uta")
    assert team_role(game, "UTAH") == "home"
    assert team_role(game, "MIN") == "away"


# --- team abbreviation ------------------------------------------------------


def test_the_team_name_maps_to_its_abbreviation():
    assert team_abbreviation("76ers", _game()) == "phi"


def test_the_team_abbreviation_is_kept_as_is():
    assert team_abbreviation("phi", _game()) == "phi"


def test_an_unknown_team_falls_back_to_its_lowercase_name():
    assert team_abbreviation("Bulls") == "bulls"


# --- settlement -------------------------------------------------------------


def test_a_winning_trade_pays_one_a_share():
    outcome = settle_trade(_trade(), _game(), [_result(110, 90)])

    assert outcome["settled"] is True
    assert outcome["outcome"] == WIN
    assert outcome["won"] is True
    assert outcome["payout"] == 1.0
    # Bought at 0.34, paid 1.00, 5 shares.
    assert outcome["pnl"] == 3.30


def test_a_losing_trade_pays_nothing():
    outcome = settle_trade(_trade(), _game(), [_result(90, 110)])

    assert outcome["settled"] is True
    assert outcome["outcome"] == LOSS
    assert outcome["won"] is False
    assert outcome["payout"] == 0.0
    assert outcome["pnl"] == -1.70


def test_the_final_score_is_reported():
    outcome = settle_trade(_trade(), _game(), [_result(110, 90)])
    assert outcome["final_score"] == "110-90"


def test_an_unfinished_game_leaves_the_trade_pending():
    outcome = settle_trade(_trade(), _game(), [])

    assert outcome["settled"] is False
    assert outcome["outcome"] == PENDING
    assert outcome["pnl"] is None


def test_a_tie_leaves_the_trade_pending():
    # A moneyline cannot settle on a tie, so no winner is guessed.
    outcome = settle_trade(_trade(), _game(), [_result(100, 100)])

    assert outcome["settled"] is False
    assert outcome["outcome"] == PENDING


def test_an_unfilled_recovery_sell_settles_at_the_resolution_value():
    # The recovery sell is recorded whether or not it traded. Without the
    # fill flag the position settles at the game's result, not at the
    # resting recovery price.
    outcome = settle_trade(_trade(sell_filled=False), _game(), [_result(110, 90)])

    assert outcome["sell_filled"] is False
    assert outcome["payout"] == 1.0
    assert outcome["pnl"] == 3.30


def test_a_filled_recovery_sell_settles_at_its_price():
    outcome = settle_trade(
        _trade(sell_filled=True), _game(), [_result(90, 110)]
    )

    assert outcome["sell_filled"] is True
    # The sell filled at 0.68, so that is the realised price - not the 0.00
    # a losing team would have paid at resolution.
    assert outcome["payout"] == 0.68
    assert outcome["pnl"] == 1.70


def test_the_game_records_the_recovery_fill():
    # The fill flag is recorded on the game by the listener, so a trade
    # without it still sees it.
    outcome = settle_trade(
        _trade(), _game(sell_filled=True), [_result(90, 110)]
    )

    assert outcome["sell_filled"] is True
    assert outcome["payout"] == 0.68


def test_a_trade_with_no_fill_is_not_settled():
    outcome = settle_trade(
        _trade(buy_price=None, filled_size=None), _game(), [_result(110, 90)]
    )

    assert outcome["settled"] is False
    assert outcome["pnl"] is None


def test_a_trade_with_no_size_is_not_settled():
    outcome = settle_trade(
        _trade(filled_size=0, size=None), _game(), [_result(110, 90)]
    )

    assert outcome["settled"] is False


def test_a_result_without_a_score_is_not_settled():
    outcome = settle_trade(
        _trade(),
        _game(),
        [{"away_team": {"abbreviation": "phi"}, "home_team": {"abbreviation": "bkn"}}],
    )

    assert outcome["settled"] is False


def test_the_home_team_can_be_the_winner():
    trade = _trade(team="Nets")
    outcome = settle_trade(trade, _game(), [_result(90, 110)])

    assert outcome["outcome"] == WIN
    assert outcome["pnl"] == 3.30


def test_a_partial_fill_is_settled_on_the_filled_size():
    outcome = settle_trade(_trade(filled_size=2), _game(), [_result(110, 90)])

    assert outcome["pnl"] == 1.32
