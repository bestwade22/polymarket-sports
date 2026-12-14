"""Tests for the dashboard view-model builder."""

from typing import Any, Optional

from src.analysis.exporter import build_dashboard, game_view, trade_view


class FakeStore:
    def __init__(self, items: list[dict[str, Any]]):
        self.items = items

    def get_games_for_date(self, day: str) -> list[dict[str, Any]]:
        return list(self.items)


def _game_item(**overrides: Any) -> dict[str, Any]:
    item = {
        "sk": "META",
        "slug": "nba-phi-bkn-2026-11-16",
        "status": "traded",
        "away_team": "76ers",
        "home_team": "Nets",
        "away_abbr": "PHI",
        "home_abbr": "BKN",
        "start_time": "2026-11-17T00:30:00Z",
        "monitored_team": "76ers",
        "monitored_pre_game_mid": 0.68,
        "buy_price": 0.34,
        "sell_price": 0.68,
        "filled_size": 5,
    }
    item.update(overrides)
    return item


def _trade_item(**overrides: Any) -> dict[str, Any]:
    item = {
        "sk": "TRADE#1794875400#t1",
        "slug": "nba-phi-bkn-2026-11-16",
        "ts": 1794875400,
        "team": "76ers",
        "status": "filled",
        "buy_price": 0.34,
        "sell_price": 0.68,
        "filled_size": 5,
    }
    item.update(overrides)
    return item


def test_game_view_shape():
    view = game_view(_game_item())
    assert view["matchup"] == "76ers @ Nets"
    assert view["pre_game_mid"] == 0.68
    assert view["buy_price"] == 0.34


def test_trade_view_computes_edge_and_pnl():
    view = trade_view(_trade_item())
    assert view["implied_edge"] == 0.34
    assert view["pnl"] == 1.70


def test_trade_view_without_prices_has_no_pnl():
    view = trade_view(_trade_item(buy_price=None, sell_price=None))
    assert view["implied_edge"] is None
    assert view["pnl"] is None


def test_build_dashboard_splits_games_trades_and_logs():
    items = [
        _game_item(),
        _trade_item(),
        {
            "sk": "LOG#1794875400#0001",
            "slug": "nba-phi-bkn-2026-11-16",
            "ts": 1794875400,
            "message": "armed",
            "fields": {"monitored_team": "76ers"},
        },
    ]
    payload = build_dashboard("2026-11-16", store=FakeStore(items))
    assert payload["date"] == "2026-11-16"
    assert len(payload["games"]) == 1
    assert len(payload["trades"]) == 1
    assert len(payload["logs"]) == 1
    assert payload["games"][0]["trade_count"] == 1


def test_build_dashboard_summary_counts():
    items = [
        _game_item(),
        _game_item(slug="nba-lal-bos-2026-11-16", status="armed", away_team="Lakers"),
        _trade_item(),
    ]
    payload = build_dashboard("2026-11-16", store=FakeStore(items))
    summary = payload["summary"]
    assert summary["game_count"] == 2
    assert summary["trade_count"] == 1
    assert summary["armed_count"] == 1
    assert summary["traded_count"] == 1
    assert summary["realised_pnl"] == 1.70


def test_build_dashboard_marks_to_market():
    items = [_game_item(), _trade_item()]
    payload = build_dashboard(
        "2026-11-16",
        store=FakeStore(items),
        live_prices={"nba-phi-bkn-2026-11-16": {"best_bid": 0.5, "best_ask": 0.52}},
    )
    assert payload["games"][0]["mark_to_market"] == 0.80
    assert payload["summary"]["mark_to_market"] == 0.80
    assert payload["summary"]["total_pnl"] == 2.50


def test_build_dashboard_without_live_prices_omits_the_mark():
    items = [_game_item(), _trade_item()]
    payload = build_dashboard("2026-11-16", store=FakeStore(items))
    assert "mark_to_market" not in payload["games"][0]
    assert payload["summary"]["mark_to_market"] == 0


def test_build_dashboard_ignores_unfilled_trades_in_realised_pnl():
    items = [_game_item(), _trade_item(status="buy_unfilled")]
    payload = build_dashboard("2026-11-16", store=FakeStore(items))
    assert payload["summary"]["realised_pnl"] == 0


def test_game_view_exposes_the_lowest_bid_and_the_snapshot_time():
    view = game_view(
        _game_item(
            lowest_bid=0.34,
            lowest_bid_ts=1794875400,
            pre_game_snapshot_ts=1794870000,
        )
    )
    assert view["lowest_bid"] == 0.34
    assert view["lowest_bid_ts"] == 1794875400
    assert view["pre_game_snapshot_ts"] == 1794870000


def test_game_view_falls_back_to_the_older_snapshot_field():
    view = game_view(_game_item(pre_game_snapshotted_at=1794870000))
    assert view["pre_game_snapshot_ts"] == 1794870000


def test_game_view_without_a_lowest_bid_has_none():
    view = game_view(_game_item())
    assert view["lowest_bid"] is None
    assert view["pre_game_snapshot_ts"] is None


def test_game_view_builds_the_polymarket_event_url():
    view = game_view(_game_item())
    assert view["polymarket_url"] == (
        "https://polymarket.com/event/nba-phi-bkn-2026-11-16"
    )


def test_game_view_without_a_slug_has_no_polymarket_url():
    view = game_view(_game_item(slug=""))
    assert view["polymarket_url"] == ""


def test_game_view_exposes_the_lowest_bid_game_time():
    # The dashboard shows when in the game the low-water mark was set, so
    # the reader can tell a first-half dip from a second-half one.
    view = game_view(
        _game_item(
            lowest_bid=0.34,
            lowest_bid_period=2,
            lowest_bid_clock="4:15",
            lowest_bid_game_clock="Q2 4:15",
        )
    )
    assert view["lowest_bid_period"] == 2
    assert view["lowest_bid_clock"] == "4:15"
    assert view["lowest_bid_game_clock"] == "Q2 4:15"


def test_game_view_without_a_lowest_bid_game_time_has_none():
    view = game_view(_game_item())
    assert view["lowest_bid_game_clock"] is None
    assert view["lowest_bid_period"] is None
    assert view["lowest_bid_clock"] is None


def test_game_view_exposes_the_trigger_game_time():
    view = game_view(
        _game_item(trigger_period=2, trigger_clock="6:10", trigger_game_clock="Q2 6:10")
    )
    assert view["trigger_period"] == 2
    assert view["trigger_clock"] == "6:10"
    assert view["trigger_game_clock"] == "Q2 6:10"


def test_trade_view_exposes_the_trigger_game_time():
    view = trade_view(
        _trade_item(trigger_period=2, trigger_clock="6:10", trigger_game_clock="Q2 6:10")
    )
    assert view["trigger_period"] == 2
    assert view["trigger_clock"] == "6:10"
    assert view["trigger_game_clock"] == "Q2 6:10"


def test_trade_view_without_a_trigger_game_time_has_none():
    view = trade_view(_trade_item())
    assert view["trigger_game_clock"] is None


def test_build_dashboard_carries_the_game_times_through():
    items = [
        _game_item(
            lowest_bid_period=1,
            lowest_bid_clock="8:00",
            lowest_bid_game_clock="Q1 8:00",
        ),
        _trade_item(trigger_period=2, trigger_clock="6:10", trigger_game_clock="Q2 6:10"),
    ]
    payload = build_dashboard("2026-11-16", store=FakeStore(items))
    assert payload["games"][0]["lowest_bid_game_clock"] == "Q1 8:00"
    assert payload["trades"][0]["trigger_game_clock"] == "Q2 6:10"


def test_game_view_exposes_the_first_half_low():
    view = game_view(
        _game_item(
            lowest_bid=0.30,
            lowest_bid_period=4,
            lowest_bid_clock="5:34",
            lowest_bid_game_clock="Q4 5:34",
            lowest_bid_first_half=0.44,
            lowest_bid_first_half_ts=1794870000,
            lowest_bid_first_half_period=2,
            lowest_bid_first_half_clock="4:15",
            lowest_bid_first_half_game_clock="Q2 4:15",
        )
    )
    assert view["lowest_bid"] == 0.30
    assert view["lowest_bid_game_clock"] == "Q4 5:34"
    assert view["lowest_bid_first_half"] == 0.44
    assert view["lowest_bid_first_half_ts"] == 1794870000
    assert view["lowest_bid_first_half_period"] == 2
    assert view["lowest_bid_first_half_clock"] == "4:15"
    assert view["lowest_bid_first_half_game_clock"] == "Q2 4:15"


def test_game_view_without_a_first_half_low_has_none():
    view = game_view(_game_item())
    assert view["lowest_bid_first_half"] is None
    assert view["lowest_bid_first_half_game_clock"] is None


def _result(away_score: int, home_score: int) -> dict[str, Any]:
    return {
        "away_team": {"abbreviation": "phi"},
        "home_team": {"abbreviation": "bkn"},
        "away_score": away_score,
        "home_score": home_score,
        "status": "final",
    }


def test_a_trade_is_settled_against_the_final_result():
    items = [_game_item(), _trade_item()]
    payload = build_dashboard(
        "2026-11-16", store=FakeStore(items), results=[_result(110, 90)]
    )

    trade = payload["trades"][0]
    assert trade["settled"] is True
    assert trade["outcome"] == "win"
    assert trade["won"] is True
    # Bought at 0.34, paid 1.00, 5 shares.
    assert trade["settled_pnl"] == 3.30
    assert trade["final_score"] == "110-90"


def test_a_losing_trade_is_settled_as_a_loss():
    items = [_game_item(), _trade_item()]
    payload = build_dashboard(
        "2026-11-16", store=FakeStore(items), results=[_result(90, 110)]
    )

    trade = payload["trades"][0]
    assert trade["outcome"] == "loss"
    assert trade["won"] is False
    assert trade["settled_pnl"] == -1.70


def test_an_unfinished_game_leaves_the_trade_pending():
    items = [_game_item(), _trade_item()]
    payload = build_dashboard("2026-11-16", store=FakeStore(items), results=[])

    trade = payload["trades"][0]
    assert trade["settled"] is False
    assert trade["outcome"] == "pending"
    assert trade["settled_pnl"] is None


def test_the_summary_counts_the_wins_and_losses():
    items = [_game_item(), _trade_item()]
    payload = build_dashboard(
        "2026-11-16", store=FakeStore(items), results=[_result(110, 90)]
    )

    assert payload["summary"]["wins"] == 1
    assert payload["summary"]["losses"] == 0
    assert payload["summary"]["settled_pnl"] == 3.30


def test_a_settled_trade_is_not_counted_twice():
    # The implied recovery-sell profit and the settled profit are two
    # views of the same trade, so only one of them counts.
    items = [_game_item(), _trade_item()]
    payload = build_dashboard(
        "2026-11-16", store=FakeStore(items), results=[_result(110, 90)]
    )

    # The trade's implied edge was +0.34 * 5 = 1.70. Once the game is
    # over that is not a separate profit.
    assert payload["summary"]["realised_pnl"] == 0
    assert payload["summary"]["total_pnl"] == 3.30


def test_the_per_game_trades_carry_the_settlement():
    items = [_game_item(), _trade_item()]
    payload = build_dashboard(
        "2026-11-16", store=FakeStore(items), results=[_result(110, 90)]
    )

    game = payload["games"][0]
    assert game["trades"][0]["outcome"] == "win"
    assert game["settled_pnl"] == 3.30


# --- the game's own result ---------------------------------------------------


def test_a_game_carries_its_final_result():
    items = [_game_item()]
    payload = build_dashboard(
        "2026-11-16", store=FakeStore(items), results=[_result(110, 90)]
    )

    result = payload["games"][0]["result"]
    assert result["final_score"] == "110-90"
    assert result["away_score"] == 110
    assert result["home_score"] == 90
    assert result["winner"] == "away"
    # The 76ers are the away team here, and they won.
    assert result["monitored_won"] is True


def test_the_monitored_team_can_lose_while_its_side_wins():
    # Monitored team is home (Nets); the away team won.
    items = [_game_item(monitored_team="Nets")]
    payload = build_dashboard(
        "2026-11-16", store=FakeStore(items), results=[_result(110, 90)]
    )

    result = payload["games"][0]["result"]
    assert result["winner"] == "away"
    assert result["monitored_won"] is False


def test_an_unfinished_game_has_no_result():
    payload = build_dashboard("2026-11-16", store=FakeStore([_game_item()]), results=[])
    assert payload["games"][0]["result"] is None


def test_a_game_without_a_known_matchup_has_no_result():
    # The score feed matched a different pair, so nothing is settled.
    other = {
        "away_team": {"abbreviation": "lal"},
        "home_team": {"abbreviation": "bos"},
        "away_score": 100,
        "home_score": 90,
    }
    payload = build_dashboard(
        "2026-11-16", store=FakeStore([_game_item()]), results=[other]
    )
    assert payload["games"][0]["result"] is None


def test_game_view_exposes_the_trigger_threshold():
    view = game_view(_game_item(trigger_threshold=0.34))
    assert view["trigger_threshold"] == 0.34


def test_build_dashboard_can_skip_the_listener_and_logs():
    # What the older days of a scroll batch ask for: games and trades only.
    items = [
        _game_item(),
        _trade_item(),
        {"sk": "LOG#1794875400#0001", "slug": "nba-phi-bkn-2026-11-16", "message": "armed"},
    ]
    payload = build_dashboard(
        "2026-11-16", store=FakeStore(items), with_listener=False, with_logs=False
    )
    assert payload["logs"] == []
    assert payload["games"]
    assert payload["trades"]



