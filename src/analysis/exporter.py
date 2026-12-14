"""Build the dashboard view model from DynamoDB.

One GSI query per day returns the games, their trades and their logs.
The result is the exact JSON the dashboard API serves and the local
``dashboard-export`` command writes.

P&L has three parts:

* **settled** - the profit of a trade whose game is over: a winning team
  pays 1.00 a share, a losing team pays 0.00 (or the recovery sell price
  when that order actually filled).
* **realised** - the profit of trades whose recovery sell has filled;
* **mark-to-market** - the value of open positions at the live best bid.
"""

import logging
from datetime import date, datetime, timezone
from typing import Any, Optional

from config.settings import EXPORT_DIR, settings, today_et
from src.analysis.settlement import (
    match_result,
    settle_trade,
    team_abbreviation,
    team_role,
)
from src.api.dynamo_store import DynamoStore
from src.trade.window import window_is_open

logger = logging.getLogger(__name__)

META_SK = "META"


def _num(value: Any) -> Optional[float]:
    """Coerce a stored number to a float.

    DynamoDB returns every number as a ``Decimal``, which is not JSON
    serialisable - the dashboard API would emit ``"0.32"`` instead of
    ``0.32``. Every numeric field that leaves the exporter goes through here.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _num_or(value: Any, fallback: float = 0.0) -> float:
    number = _num(value)
    return fallback if number is None else number


def _score(value: Any) -> Optional[int]:
    """An integer score, or None when it is missing."""
    number = _num(value)
    if number is None:
        return None
    try:
        return int(number)
    except (TypeError, ValueError):
        return None


def _prices_view(prices: Any) -> dict[str, Any]:
    """Normalise the per-team pre-game price snapshots to JSON-safe floats."""
    if not isinstance(prices, dict):
        return {}
    out: dict[str, Any] = {}
    for team, snapshot in prices.items():
        if not isinstance(snapshot, dict):
            continue
        out[str(team)] = {
            "role": snapshot.get("role"),
            "abbreviation": snapshot.get("abbreviation"),
            "token_id": snapshot.get("token_id"),
            "bid": _num(snapshot.get("bid")),
            "ask": _num(snapshot.get("ask")),
            "mid": _num(snapshot.get("mid")),
            "ts": _num(snapshot.get("ts")),
        }
    return out


def _split_items(items: list[dict[str, Any]]) -> tuple[list[dict], list[dict], list[dict]]:
    """Split a day's items into games, trades and logs."""
    games: list[dict[str, Any]] = []
    trades: list[dict[str, Any]] = []
    logs: list[dict[str, Any]] = []
    for item in items:
        sk = str(item.get("sk") or "")
        if sk == META_SK:
            games.append(item)
        elif sk.startswith("TRADE#"):
            trades.append(item)
        elif sk.startswith("LOG#"):
            logs.append(item)
    games.sort(key=lambda g: str(g.get("start_time") or ""))
    trades.sort(key=lambda t: int(t.get("ts") or 0))
    logs.sort(key=lambda l: str(l.get("sk") or ""))
    return games, trades, logs


def _polymarket_url(slug: Any) -> str:
    """The Polymarket event page for a game's slug.

    The bot's slugs are the Gamma event slugs (``nba-det-orl-2026-11-24``),
    which map directly onto the public event URL.
    """
    text = str(slug or "").strip()
    if not text:
        return ""
    return f"https://polymarket.com/event/{text}"


def game_view(game: dict[str, Any]) -> dict[str, Any]:
    """A compact view of one game for the dashboard."""
    slug = str(game.get("slug") or "")
    return {
        "slug": game.get("slug"),
        "status": game.get("status"),
        "matchup": f"{game.get('away_team')} @ {game.get('home_team')}",
        "away_team": game.get("away_team"),
        "away_abbr": game.get("away_abbr"),
        "away_record": game.get("away_record"),
        "home_team": game.get("home_team"),
        "home_abbr": game.get("home_abbr"),
        "home_record": game.get("home_record"),
        "start_time": game.get("start_time"),
        "monitored_team": game.get("monitored_team"),
        "opponent_team": game.get("opponent_team"),
        "pre_game_mid": _num(game.get("monitored_pre_game_mid")),
        "pre_game_bid": _num(game.get("monitored_pre_game_bid")),
        "pre_game_ask": _num(game.get("monitored_pre_game_ask")),
        # When the pre-game snapshot was taken, and the lowest bid the
        # listener saw for the monitored team.
        "pre_game_snapshot_ts": _num(
            game.get("pre_game_snapshot_ts") or game.get("pre_game_snapshotted_at")
        ),
        "lowest_bid": _num(game.get("lowest_bid")),
        "lowest_bid_ts": _num(game.get("lowest_bid_ts")),
        # The game state when the low-water mark was set, e.g. "Q2 6:10".
        "lowest_bid_period": game.get("lowest_bid_period"),
        "lowest_bid_clock": game.get("lowest_bid_clock"),
        "lowest_bid_game_clock": game.get("lowest_bid_game_clock"),
        # The lowest bid seen *before* the halftime cutoff - the lowest
        # price that was still tradeable. A price that only bottoms out in
        # the second half is not a tradeable dip, so it is reported
        # separately from the whole-game low.
        "lowest_bid_first_half": _num(game.get("lowest_bid_first_half")),
        "lowest_bid_first_half_ts": _num(game.get("lowest_bid_first_half_ts")),
        "lowest_bid_first_half_period": game.get("lowest_bid_first_half_period"),
        "lowest_bid_first_half_clock": game.get("lowest_bid_first_half_clock"),
        "lowest_bid_first_half_game_clock": game.get("lowest_bid_first_half_game_clock"),
        "polymarket_url": _polymarket_url(slug),
        # The trigger price the pre-game snapshot armed the game with: the
        # monitored team's pre-game mid times the drop ratio. It is the
        # threshold the "Threshold" filter compares the lowest bid against.
        "trigger_threshold": _num(game.get("trigger_threshold")),
        "trigger_price": _num(game.get("trigger_price")),
        "triggered_at": _num(game.get("triggered_at")),
        # The game state when the trigger fired, e.g. "Q2 6:10".
        "trigger_period": game.get("trigger_period"),
        "trigger_clock": game.get("trigger_clock"),
        "trigger_game_clock": game.get("trigger_game_clock"),
        "pre_game_prices": _prices_view(game.get("pre_game_prices")),
        "buy_price": _num(game.get("buy_price")),
        "buy_order_id": game.get("buy_order_id"),
        "sell_price": _num(game.get("sell_price")),
        "sell_order_id": game.get("sell_order_id"),
        "sell_filled": bool(game.get("sell_filled")),
        "filled_size": _num(game.get("filled_size")),
        "away_standings": game.get("away_standings"),
        "home_standings": game.get("home_standings"),
        "open_interest": game.get("open_interest"),
    }


def game_result(
    game: dict[str, Any],
    results: Optional[list[dict[str, Any]]],
) -> Optional[dict[str, Any]]:
    """The final result of a game, as the dashboard shows it.

    Returns ``{"away_score", "home_score", "final_score", "winner",
    "monitored_won", "status"}`` or None while the game is unfinished.

    ``winner`` is the winning side ("away" / "home") and ``monitored_won``
    says whether the team the bot was watching won - the two are different
    questions when the bot monitored the away team and the home team won.
    """
    if not results:
        return None
    result = match_result(game, results)
    if result is None:
        return None

    away_score = _score(result.get("away_score"))
    home_score = _score(result.get("home_score"))
    if away_score is None or home_score is None or away_score == home_score:
        return None

    winner = "away" if away_score > home_score else "home"
    monitored = team_abbreviation(game.get("monitored_team"), game)
    monitored_role = team_role(game, monitored) if monitored else None

    return {
        "away_score": away_score,
        "home_score": home_score,
        "final_score": f"{away_score}-{home_score}",
        "winner": winner,
        # The abbreviation of the winning team, for the table cell.
        "winner_abbr": game.get(f"{winner}_abbr"),
        "monitored_won": (monitored_role == winner) if monitored_role else None,
        "status": result.get("status"),
    }


def trade_view(
    trade: dict[str, Any],
    game: Optional[dict[str, Any]] = None,
    results: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """A compact view of one trade.

    ``game`` and ``results`` are optional: when both are given, the trade
    is settled against the game's final result, so the dashboard can show
    whether it won or lost and what it made.
    """
    buy_price = _num(trade.get("buy_price"))
    sell_price = _num(trade.get("sell_price"))
    size = _num(trade.get("filled_size") or trade.get("size")) or 0
    edge = None
    if buy_price is not None and sell_price is not None:
        edge = round(sell_price - buy_price, 4)
    pnl = None
    if edge is not None:
        pnl = round(edge * size, 4)

    view = {
        "slug": trade.get("slug"),
        "ts": _num(trade.get("ts")),
        "team": trade.get("team"),
        "matchup": trade.get("matchup"),
        "status": trade.get("status"),
        "reason": trade.get("reason"),
        "buy_price": buy_price,
        "sell_price": sell_price,
        "size": _num(trade.get("size")),
        "filled_size": _num(trade.get("filled_size")),
        "buy_order_id": trade.get("buy_order_id"),
        "sell_order_id": trade.get("sell_order_id"),
        "trigger_price": _num(trade.get("trigger_price")),
        "pre_game_mid": _num(trade.get("pre_game_mid")),
        # The game state when the trigger fired, e.g. "Q2 6:10".
        "trigger_period": trade.get("trigger_period"),
        "trigger_clock": trade.get("trigger_clock"),
        "trigger_game_clock": trade.get("trigger_game_clock"),
        "implied_edge": edge,
        "pnl": pnl,
        "dry_run": trade.get("dry_run"),
    }

    if game is not None and results is not None:
        settlement = settle_trade(trade, game, results)
        view.update(
            {
                "settled": settlement["settled"],
                "outcome": settlement["outcome"],
                "won": settlement["won"],
                "payout": settlement["payout"],
                "settled_pnl": settlement["pnl"],
                "sell_filled": settlement["sell_filled"],
                "final_score": settlement["final_score"],
                "winner": settlement["winner"],
            }
        )

    return view


def _safe_read(read) -> Optional[dict[str, Any]]:
    """Read a record, returning None when it is missing or unreadable.

    The health, scale and window records are written by other jobs, so any
    of them may be absent (or the read may fail). The dashboard must still
    render, so a failed read is logged and treated as "no record".
    """
    try:
        return read()
    except Exception as exc:  # noqa: BLE001
        logger.warning("dashboard: could not read the listener state: %s", exc)
        return None


def listener_health_view(
    health: Optional[dict[str, Any]],
    scale: Optional[dict[str, Any]],
    window: Optional[dict[str, Any]],
) -> dict[str, Any]:
    """The listener's health, scale-up/down times and window for the dashboard.

    ``health`` is the record the Fargate listener writes on every heartbeat,
    ``scale`` the record the scaler writes when it changes the desired
    count, and ``window`` the derived on-window for the day.

    All three are optional: the dashboard shows what is known and leaves
    the rest blank, rather than guessing.

    This function never raises. The listener's records are written by
    other jobs and their shape is not under the dashboard's control, so a
    malformed record must degrade the panel, not fail the whole page.
    """
    try:
        return _listener_health_view(health, scale, window)
    except Exception as exc:  # noqa: BLE001
        logger.warning("dashboard: could not build the listener health view: %s", exc)
        return {
            "state": "unknown",
            "messages": [],
            "scale_up_at": None,
            "scale_down_at": None,
            "window_start_ts": None,
            "window_end_ts": None,
            "window_open": None,
        }


def _listener_health_view(
    health: Optional[dict[str, Any]],
    scale: Optional[dict[str, Any]],
    window: Optional[dict[str, Any]],
) -> dict[str, Any]:
    """The body of :func:`listener_health_view`, without the safety net."""
    health = health or {}
    scale = scale or {}
    window = window or {}

    state = health.get("state")
    last_heartbeat = _num(health.get("last_heartbeat_ts"))
    now = int(datetime.now(timezone.utc).timestamp())

    # The heartbeat is stale if it is older than three polling intervals.
    stale_after = max(300, settings.snapshot_interval_minutes * 60 * 3)
    heartbeat_age = None
    if last_heartbeat is not None:
        heartbeat_age = int(now - last_heartbeat)
        if state == "running" and heartbeat_age > stale_after:
            state = "stale"

    messages = []
    for entry in health.get("messages") or []:
        if not isinstance(entry, dict):
            continue
        messages.append(
            {"ts": _num(entry.get("ts")), "message": entry.get("message")}
        )

    return {
        "state": state or "unknown",
        "started_ts": _num(health.get("started_ts")),
        "last_heartbeat_ts": last_heartbeat,
        "heartbeat_age_seconds": heartbeat_age,
        "stopped_ts": _num(health.get("stopped_ts")),
        "last_message": health.get("last_message"),
        "armed_count": _num(health.get("armed_count")),
        "token_count": _num(health.get("token_count")),
        "pid": health.get("pid"),
        "messages": messages,
        "scale_up_at": _num(scale.get("scale_up_at")),
        "scale_down_at": _num(scale.get("scale_down_at")),
        "last_scale_ts": _num(scale.get("last_scale_ts")),
        "desired_count": _num(scale.get("desired_count")),
        "window_start_ts": _num(window.get("start_ts")),
        "window_end_ts": _num(window.get("end_ts")),
        "window_open": window_is_open(window) if window else None,
    }


def fetch_results(day: str) -> list[dict[str, Any]]:
    """The finished games of a slate, with their final scores.

    The dashboard needs them to settle a trade: a winning team pays 1.00 a
    share and a losing team 0.00, and that is only known once the game is
    over.

    A failure is logged and swallowed: an unreachable scoreboard must not
    take the whole dashboard down. The trades simply stay pending.
    """
    try:
        from src.api.nba_client import NbaClient

        target = date.fromisoformat(day)
        return NbaClient().fetch_final_results(settings.sports_league, target_date=target)
    except Exception as exc:  # noqa: BLE001
        logger.warning("dashboard: could not fetch the final results for %s: %s", day, exc)
        return []


def build_dashboard(
    day: Optional[str] = None,
    *,
    store: Optional[DynamoStore] = None,
    live_prices: Optional[dict[str, dict[str, Any]]] = None,
    results: Optional[list[dict[str, Any]]] = None,
    with_listener: bool = True,
    with_logs: bool = True,
) -> dict[str, Any]:
    """Build the dashboard payload for one ET date.

    ``live_prices`` maps a slug to ``{"best_bid": ..., "best_ask": ...}`` and
    is used for the mark-to-market column. When it is absent, the mark-to-market
    value is omitted rather than guessed.

    ``results`` is the list of finished games with their final scores. When
    it is given, a trade whose game is over is settled and reported as a win
    or a loss. When it is absent the trades stay pending - the results are
    fetched by the caller (see :func:`fetch_results`), so this function
    never touches the network.

    ``with_listener`` and ``with_logs`` trim the payload for the extra days
    the dashboard appends while scrolling: an older day needs its games and
    trades, not a second copy of the listener panel or the activity log.
    """
    dynamo = store or DynamoStore()
    target = day or today_et().isoformat()

    items = dynamo.get_games_for_date(target)
    games, trades, logs = _split_items(items)

    # The listener's health, its scale-up/down times and the day's window.
    # Each read is independent: a missing record is not an error, it just
    # means the dashboard has nothing to show for that part.
    health = _safe_read(lambda: dynamo.get_listener_health(target)) if with_listener else None
    scale = _safe_read(lambda: dynamo.get_scale_record(target)) if with_listener else None
    window = _safe_read(lambda: dynamo.get_schedule_window(target)) if with_listener else None

    results = results or []

    trades_by_slug: dict[str, list[dict[str, Any]]] = {}
    for trade in trades:
        trades_by_slug.setdefault(str(trade.get("slug")), []).append(trade)

    game_views = []
    total_realised = 0.0
    total_mark = 0.0
    total_settled = 0.0
    wins = 0
    losses = 0

    for game in games:
        slug = str(game.get("slug"))
        view = game_view(game)
        # The game's final result, once the game is over. It is attached to
        # every game (not just traded ones) so the dashboard can show the
        # score for the whole slate.
        view["result"] = game_result(game, results)
        slug_trades = trades_by_slug.get(slug, [])
        view["trade_count"] = len(slug_trades)
        view["trades"] = [trade_view(t, game, results) for t in slug_trades]

        realised = 0.0
        settled_pnl = 0.0
        for trade in slug_trades:
            trade_view_item = trade_view(trade, game, results)
            pnl = trade_view_item["pnl"]
            is_settled = bool(trade_view_item.get("settled"))

            # A settled trade's profit is decided by the game result, so
            # it is counted in ``settled_pnl``. The implied recovery-sell
            # profit is only counted for the trades that are still open -
            # counting both would count the same trade twice.
            if pnl is not None and trade.get("status") in ("filled", "simulated"):
                if not is_settled:
                    realised += pnl

            # The settled P&L is the real profit: a winning team pays
            # 1.00 a share, a losing team 0.00. It only exists once the
            # game is over.
            settled = trade_view_item.get("settled_pnl")
            if settled is not None:
                settled_pnl += settled
                if trade_view_item.get("outcome") == "win":
                    wins += 1
                elif trade_view_item.get("outcome") == "loss":
                    losses += 1

        view["realised_pnl"] = round(realised, 4)
        view["settled_pnl"] = round(settled_pnl, 4)
        total_realised += realised
        total_settled += settled_pnl

        # Mark-to-market: value open positions at the live best bid.
        mark = None
        if live_prices and slug in live_prices:
            bid = _num(live_prices[slug].get("best_bid"))
            buy_price = _num(view.get("buy_price"))
            filled = _num(view.get("filled_size"))
            if bid is not None and buy_price is not None and filled:
                mark = round((bid - buy_price) * filled, 4)
        if mark is not None:
            view["mark_to_market"] = mark
            total_mark += mark

        game_views.append(view)

    # The top-level trade list carries the same settlement as the per-game
    # one, so the trades table can show the outcome of each trade.
    trade_views = []
    games_by_slug = {str(g.get("slug")): g for g in games}
    for trade in trades:
        trade_views.append(
            trade_view(trade, games_by_slug.get(str(trade.get("slug"))), results)
        )

    return {
        "date": target,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "games": game_views,
        "listener": listener_health_view(health, scale, window),
        "trades": trade_views,
        "logs": [
            {
                "slug": l.get("slug"),
                "ts": _num(l.get("ts")),
                "message": l.get("message"),
                "fields": l.get("fields"),
            }
            for l in logs
        ] if with_logs else [],
        "summary": {
            "game_count": len(game_views),
            "trade_count": len(trades),
            "armed_count": sum(1 for g in game_views if g.get("status") == "armed"),
            "triggered_count": sum(1 for g in game_views if g.get("status") == "triggered"),
            "traded_count": sum(1 for g in game_views if g.get("status") == "traded"),
            "wins": wins,
            "losses": losses,
            "realised_pnl": round(total_realised, 4),
            "settled_pnl": round(total_settled, 4),
            "mark_to_market": round(total_mark, 4),
            # Each trade contributes exactly once: a settled trade through
            # its game result, an open one through the implied value of
            # its recovery sell.
            "total_pnl": round(total_settled + total_realised + total_mark, 4),
        },
        "config": {
            "price_drop_ratio": settings.price_drop_ratio,
            "share_count": settings.share_count,
            "pre_game_snapshot_minutes": settings.pre_game_snapshot_minutes,
            "dry_run": settings.dry_run,
        },
    }


def export_dashboard(
    target: Optional[date] = None, *, store: Optional[DynamoStore] = None
):
    """Write the dashboard payload for a date to a local JSON file."""
    import json

    day = (target or today_et()).isoformat()
    # The finished games of the slate, so a trade whose game is over is
    # settled and shown as a win or a loss.
    payload = build_dashboard(day, store=store, results=fetch_results(day))
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = EXPORT_DIR / f"dashboard_{day}.json"
    path.write_text(json.dumps(payload, indent=2, default=str))
    logger.info("dashboard: export written to %s", path)
    return path
