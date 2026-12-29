"""Tests for capturing the live game state at the trigger and at the low.

A price tick on its own does not say *when in the game* it happened. The
dashboard needs that to tell a first-half trigger from a second-half one,
so the listener records the period and the clock at the two moments that
matter: when the trigger fired, and when the lowest bid was set.
"""

import asyncio
import json
import time
from typing import Any, Optional

from src.trade.buy_sell import TradeWorker
from src.trade.listener import Listener
from src.trade.score_tracker import ScoreTracker


class FakeStore:
    def __init__(self, game: Optional[dict[str, Any]] = None):
        self.game = game
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.logs: list[tuple[str, str, dict[str, Any]]] = []
        self.trades: list[dict[str, Any]] = []
        self.claims = 0
        self.window: Optional[dict[str, Any]] = None

    def get_schedule_window(self, day: str) -> Optional[dict[str, Any]]:
        return self.window

    def get_game(self, slug: str) -> Optional[dict[str, Any]]:
        return self.game if self.game and self.game.get("slug") == slug else None

    def claim_trigger(self, slug: str, claimed_at: Optional[int] = None) -> bool:
        self.claims += 1
        return True

    def update_game(self, slug: str, updates: dict[str, Any]) -> bool:
        self.updates.append((slug, updates))
        if self.game:
            self.game.update(updates)
        return True

    def put_log(self, slug: str, message: str, fields: Optional[dict[str, Any]] = None) -> str:
        self.logs.append((slug, message, fields or {}))
        return "LOG#x"

    def put_trade(self, slug: str, trade: dict[str, Any], **_: Any) -> str:
        self.trades.append(trade)
        return f"TRADE#{trade.get('ts')}"


class FakeQueue:
    def __init__(self):
        self.published: list[dict[str, Any]] = []

    def publish_trigger(self, payload: dict[str, Any]) -> str:
        self.published.append(payload)
        return "msg-1"

    def publish_fill(self, payload: dict[str, Any]) -> str:
        self.published.append(payload)
        return "msg-2"


class FakeExecutor:
    def __init__(self):
        self.buys: list[dict[str, Any]] = []
        self.sells: list[dict[str, Any]] = []

    def buy_team(self, **kwargs: Any) -> dict[str, Any]:
        self.buys.append(kwargs)
        return {
            "dry_run": True,
            "status": "simulated",
            "order_id": "order-1",
            "price": kwargs.get("price"),
        }

    def sell_team(self, **kwargs: Any) -> dict[str, Any]:
        self.sells.append(kwargs)
        return {
            "dry_run": True,
            "status": "simulated",
            "order_id": "sell-1",
            "price": kwargs.get("price"),
        }

    def get_order(self, order_id: str) -> Optional[dict[str, Any]]:
        return None


class FakeClob:
    def __init__(self, book: Optional[dict[str, Any]] = None):
        self.book = book if book is not None else {"best_bid": 0.29, "best_ask": 0.31}

    def get_bid_ask(self, token_id: str) -> dict[str, Any]:
        return self.book


class FakeChecker:
    def game_has_open_buy_order(self, token_ids: list[str]):
        return False, []

    def token_has_open_sell_order(self, token_id: str):
        return False, []

    def game_has_position(self, token_ids: list[str]):
        return False, []

    def get_balance(self, token_id: str):
        return None

    def invalidate(self, token_id: str) -> None:
        pass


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
        "away_team": "76ers",
        "home_team": "Nets",
        "team_tokens": {
            "away": {"name": "76ers", "abbreviation": "PHI", "token_id": "token-phi"},
            "home": {"name": "Nets", "abbreviation": "BKN", "token_id": "token-bkn"},
        },
    }
    game.update(overrides)
    return game


def _listener(store: Optional[FakeStore] = None) -> tuple[Listener, FakeStore, FakeQueue]:
    store = store or FakeStore(_game())
    queue = FakeQueue()
    listener = Listener(store=store, queue=queue, dry_run=True)
    listener.games = [store.game]
    return listener, store, queue


def _set_score(listener: Listener, period: int, clock: str) -> None:
    listener.scores.apply_sports_frame(
        {
            "leagueAbbreviation": "NBA",
            "awayTeam": "PHI",
            "homeTeam": "BKN",
            "awayScore": "40",
            "homeScore": "38",
            "period": str(period),
            "clock": clock,
            "live": True,
        }
    )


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


# --- the listener -----------------------------------------------------------


def test_the_game_state_is_reported_for_a_game():
    listener, store, queue = _listener()
    _set_score(listener, 2, "6:10")

    state = listener.game_state(store.game)

    assert state["period"] == 2
    assert state["clock"] == "6:10"
    assert state["game_clock"] == "Q2 6:10"


def test_the_game_state_is_empty_when_no_score_is_known():
    listener, store, queue = _listener()

    state = listener.game_state(store.game)

    assert state["period"] is None
    assert state["clock"] is None
    assert state["game_clock"] is None


def test_the_lowest_bid_records_the_game_time_it_was_seen_at():
    listener, store, queue = _listener()
    _set_score(listener, 2, "4:15")

    _push_bid(listener, "token-phi", "0.45")
    listener.flush_lowest_prices()

    slug, updates = store.updates[-1]
    assert slug == "nba-phi-bkn-2026-11-16"
    assert updates["lowest_bid"] == 0.45
    assert updates["lowest_bid_period"] == 2
    assert updates["lowest_bid_clock"] == "4:15"
    assert updates["lowest_bid_game_clock"] == "Q2 4:15"


def test_the_lowest_bid_time_follows_the_price():
    # The low-water mark moves with the price, and so does the game time
    # recorded with it: a later low is a later moment in the game.
    listener, store, queue = _listener()
    _set_score(listener, 1, "8:00")
    _push_bid(listener, "token-phi", "0.45")
    listener.flush_lowest_prices()

    _set_score(listener, 2, "5:30")
    _push_bid(listener, "token-phi", "0.40")
    listener.flush_lowest_prices()

    slug, updates = store.updates[-1]
    assert updates["lowest_bid"] == 0.40
    assert updates["lowest_bid_game_clock"] == "Q2 5:30"


def test_the_trigger_publishes_the_game_time():
    listener, store, queue = _listener()
    _set_score(listener, 2, "6:10")

    decision = listener.build_decision(store.game, "76ers", 0.30, 0.32)
    assert decision.fired

    asyncio.run(listener.fire(store.game, decision, 0.32))

    payload = queue.published[-1]
    assert payload["trigger_period"] == 2
    assert payload["trigger_clock"] == "6:10"
    assert payload["trigger_game_clock"] == "Q2 6:10"


def test_the_trigger_records_the_game_time_on_the_game():
    listener, store, queue = _listener()
    _set_score(listener, 3, "4:05")

    decision = listener.build_decision(store.game, "76ers", 0.30, 0.32)
    asyncio.run(listener.fire(store.game, decision, 0.32))

    trigger_updates = [u for _, u in store.updates if "trigger_game_clock" in u]
    assert trigger_updates
    assert trigger_updates[-1]["trigger_game_clock"] == "Q3 4:05"
    assert trigger_updates[-1]["trigger_period"] == 3


def test_a_trigger_without_a_score_still_fires():
    # The score feeds are optional: a missing score must not stop a trade.
    listener, store, queue = _listener()

    decision = listener.build_decision(store.game, "76ers", 0.30, 0.32)
    assert decision.fired

    asyncio.run(listener.fire(store.game, decision, 0.32))

    payload = queue.published[-1]
    assert payload["trigger_game_clock"] is None
    assert payload["trigger_period"] is None


# --- the trade worker -------------------------------------------------------


def _worker(store: FakeStore) -> TradeWorker:
    worker = TradeWorker(
        store=store,
        executor=FakeExecutor(),
        clob=FakeClob(),
        dry_run=True,
    )
    worker._order_checker = FakeChecker()
    worker._position_checker = FakeChecker()
    return worker


def test_the_trade_keeps_the_game_time_from_the_trigger_message():
    store = FakeStore(_game(status="triggered"))
    worker = _worker(store)

    worker.execute_trigger(
        {
            "type": "trigger",
            "slug": "nba-phi-bkn-2026-11-16",
            "team": "76ers",
            "token_id": "token-phi",
            "trigger_price": 0.34,
            "pre_game_mid": 0.68,
            "size": 5,
            "trigger_period": 2,
            "trigger_clock": "6:10",
            "trigger_game_clock": "Q2 6:10",
        }
    )

    trade = store.trades[-1]
    assert trade["trigger_period"] == 2
    assert trade["trigger_clock"] == "6:10"
    assert trade["trigger_game_clock"] == "Q2 6:10"


def test_the_trade_falls_back_to_the_game_item_for_the_game_time():
    # A trigger published before the game time was captured still shows it,
    # because the listener also writes it onto the game item.
    store = FakeStore(
        _game(status="triggered", trigger_period=1, trigger_clock="9:45")
    )
    worker = _worker(store)

    worker.execute_trigger(
        {
            "type": "trigger",
            "slug": "nba-phi-bkn-2026-11-16",
            "team": "76ers",
            "token_id": "token-phi",
            "trigger_price": 0.34,
            "pre_game_mid": 0.68,
            "size": 5,
        }
    )

    trade = store.trades[-1]
    assert trade["trigger_period"] == 1
    assert trade["trigger_game_clock"] == "Q1 9:45"


def test_a_trade_without_any_game_time_records_none():
    store = FakeStore(_game(status="triggered"))
    worker = _worker(store)

    worker.execute_trigger(
        {
            "type": "trigger",
            "slug": "nba-phi-bkn-2026-11-16",
            "team": "76ers",
            "token_id": "token-phi",
            "trigger_price": 0.34,
            "pre_game_mid": 0.68,
            "size": 5,
        }
    )

    trade = store.trades[-1]
    assert trade["trigger_game_clock"] is None
