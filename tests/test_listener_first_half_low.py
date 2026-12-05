"""Tests for the listener's first-half low-water mark.

Two lowest prices are tracked: the lowest bid at any point in the game,
and the lowest bid seen *before* the halftime cutoff. The second is the
one that says how far the price fell while a trade was still possible.
"""

import asyncio
import json
import time
from typing import Any, Optional

from src.trade.listener import Listener


class FakeStore:
    def __init__(self, game: Optional[dict[str, Any]] = None):
        self.game = game
        self.updates: list[tuple[str, dict[str, Any]]] = []

    def get_schedule_window(self, day: str) -> Optional[dict[str, Any]]:
        return None

    def get_game(self, slug: str) -> Optional[dict[str, Any]]:
        return self.game if self.game and self.game.get("slug") == slug else None

    def claim_trigger(self, slug: str, claimed_at: Optional[int] = None) -> bool:
        return True

    def update_game(self, slug: str, updates: dict[str, Any]) -> bool:
        self.updates.append((slug, updates))
        if self.game:
            self.game.update(updates)
        return True

    def put_log(self, slug: str, message: str, fields: Optional[dict[str, Any]] = None) -> str:
        return "LOG#x"


class FakeQueue:
    def publish_trigger(self, payload: dict[str, Any]) -> str:
        return "msg-1"

    def publish_fill(self, payload: dict[str, Any]) -> str:
        return "msg-2"


def _game(**overrides: Any) -> dict[str, Any]:
    game = {
        "slug": "nba-phi-bkn-2026-11-16",
        "status": "armed",
        "start_ts": int(time.time()) - 20 * 60,
        "away_abbr": "PHI",
        "home_abbr": "BKN",
        "monitored_team": "76ers",
        "monitored_token_id": "token-phi",
        "monitored_pre_game_mid": 0.68,
        "market_id": "200",
        "tick_size": "0.001",
        "neg_risk": False,
        "team_tokens": {
            "away": {"name": "76ers", "abbreviation": "PHI", "token_id": "token-phi"},
            "home": {"name": "Nets", "abbreviation": "BKN", "token_id": "token-bkn"},
        },
    }
    game.update(overrides)
    return game


def _listener(
    period: Optional[int] = None, clock: Optional[str] = None
) -> tuple[Listener, FakeStore]:
    store = FakeStore(_game())
    listener = Listener(store=store, queue=FakeQueue(), dry_run=True)
    listener.games = [store.game]

    # The period and clock are what the cutoff is judged on, so they are
    # stubbed rather than derived from the tip-off time.
    def game_state(game: dict[str, Any]) -> dict[str, Any]:
        return {
            "period": period,
            "clock": clock,
            "game_clock": (f"Q{period} {clock}" if period else None),
        }

    listener.game_state = game_state  # type: ignore[method-assign]
    return listener, store


def _push_bid(listener: Listener, token: str, bid: str) -> None:
    raw = json.dumps(
        {
            "event_type": "price_change",
            "market": "0xmarket",
            "price_changes": [
                {
                    "asset_id": token,
                    "price": bid,
                    "size": "100",
                    "side": "SELL",
                    "best_bid": bid,
                    "best_ask": "0.70",
                }
            ],
        }
    )
    asyncio.run(listener.handle_market_frame(raw))


def test_a_first_half_dip_is_tracked_as_the_first_half_low():
    listener, store = _listener(period=1, clock="8:00")
    _push_bid(listener, "token-phi", "0.40")

    assert listener._lowest_bid_first_half["nba-phi-bkn-2026-11-16"] == 0.40
    assert listener._lowest_bids["nba-phi-bkn-2026-11-16"] == 0.40


def test_a_second_half_dip_is_only_the_whole_game_low():
    # A price that bottoms out in the third quarter is not a tradeable
    # dip: the halftime cutoff had already stopped the trade.
    listener, store = _listener(period=3, clock="5:00")
    _push_bid(listener, "token-phi", "0.20")

    assert listener._lowest_bids["nba-phi-bkn-2026-11-16"] == 0.20
    assert "nba-phi-bkn-2026-11-16" not in listener._lowest_bid_first_half


def test_a_second_half_dip_does_not_lower_the_first_half_low():
    listener, store = _listener(period=1, clock="8:00")
    _push_bid(listener, "token-phi", "0.40")

    # The game turns over and the price keeps falling.
    listener.game_state = lambda game: {  # type: ignore[method-assign]
        "period": 3,
        "clock": "5:00",
        "game_clock": "Q3 5:00",
    }
    _push_bid(listener, "token-phi", "0.20")

    assert listener._lowest_bid_first_half["nba-phi-bkn-2026-11-16"] == 0.40
    assert listener._lowest_bids["nba-phi-bkn-2026-11-16"] == 0.20


def test_an_unknown_period_counts_as_before_the_cutoff():
    # The score feeds are often silent. "No signal" must not be treated as
    # "too late", or a legal trade would never be recorded.
    listener, store = _listener(period=None)
    _push_bid(listener, "token-phi", "0.35")

    assert listener._lowest_bid_first_half["nba-phi-bkn-2026-11-16"] == 0.35


def test_flushing_writes_both_lowest_prices():
    listener, store = _listener(period=2, clock="4:15")
    _push_bid(listener, "token-phi", "0.45")

    written = listener.flush_lowest_prices()

    assert written == 1
    _, updates = store.updates[-1]
    assert updates["lowest_bid"] == 0.45
    assert updates["lowest_bid_first_half"] == 0.45
    assert updates["lowest_bid_first_half_period"] == 2
    assert updates["lowest_bid_first_half_clock"] == "4:15"
    assert updates["lowest_bid_first_half_game_clock"] == "Q2 4:15"


def test_flushing_omits_the_first_half_low_when_there_was_none():
    listener, store = _listener(period=3, clock="5:00")
    _push_bid(listener, "token-phi", "0.20")

    listener.flush_lowest_prices()

    _, updates = store.updates[-1]
    assert updates["lowest_bid"] == 0.20
    assert "lowest_bid_first_half" not in updates


def test_a_second_half_dip_does_not_lower_the_flushed_first_half_low():
    listener, store = _listener(period=2, clock="0:30")
    _push_bid(listener, "token-phi", "0.45")
    listener.flush_lowest_prices()

    listener.game_state = lambda game: {  # type: ignore[method-assign]
        "period": 4,
        "clock": "5:34",
        "game_clock": "Q4 5:34",
    }
    _push_bid(listener, "token-phi", "0.10")
    listener.flush_lowest_prices()

    _, updates = store.updates[-1]
    assert updates["lowest_bid"] == 0.10
    assert updates["lowest_bid_first_half"] == 0.45
    # The whole-game low records when in the game it bottomed.
    assert updates["lowest_bid_game_clock"] == "Q4 5:34"
