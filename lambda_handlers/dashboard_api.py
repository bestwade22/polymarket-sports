"""Lambda handler: dashboard API.

Serves the dashboard payload as JSON. The browser never sees AWS
credentials - it calls this through API Gateway.

Query parameters:
    ``date``   - the ET date, YYYY-MM-DD. Defaults to today.
    ``days``   - how many ET days to return ending at ``date``, newest
                 first. Defaults to 1. The dashboard's scroll uses it to
                 load older games in one request per batch.
    ``live``   - ``1`` to fetch live CLOB prices for mark-to-market.

The ``date`` is an **ET** date because that is what the DynamoDB
``DATE#<day>`` partitions and the Polymarket event slugs are keyed on. The
dashboard's date picker works in HKT and converts before it calls the API,
so the two never disagree.

The first day is the full payload (listener panel, logs, summary). The
extra days are trimmed to their games and trades - the dashboard appends
them to the same tables, and the listener panel and activity log belong to
the selected day only.
"""

import json
import logging
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any, Dict
from zoneinfo import ZoneInfo

from lambda_handlers.common import apply_secrets, configure_logging

logger = logging.getLogger(__name__)

# A hard cap on how many days one request may return. The dashboard asks
# for a small batch at a time while scrolling; the cap only stops a stray
# parameter from turning one request into an unbounded DynamoDB walk.
MAX_DAYS = 366


def _parse_date(raw: Any) -> str:
    if raw:
        try:
            return datetime.strptime(str(raw), "%Y-%m-%d").date().isoformat()
        except ValueError:
            pass
    return datetime.now(ZoneInfo("America/New_York")).date().isoformat()


def _parse_days(raw: Any) -> int:
    """The number of days to return, clamped to 1..MAX_DAYS."""
    try:
        days = int(str(raw))
    except (TypeError, ValueError):
        return 1
    return max(1, min(MAX_DAYS, days))


def _day_list(day: str, days: int) -> list[str]:
    """The ET days to return, newest first, ending at ``day``."""
    anchor = date.fromisoformat(day)
    return [(anchor - timedelta(days=offset)).isoformat() for offset in range(days)]


@lru_cache(maxsize=64)
def _cached_results(day: str) -> list[dict[str, Any]]:
    """A past day's final results, fetched once per warm invocation.

    A finished game never changes its score, so a day that is entirely in
    the past can be cached. The newest day is never cached - a game on it
    may still be in progress.
    """
    from src.analysis.exporter import fetch_results

    return fetch_results(day)


def _query_params(event: Dict[str, Any]) -> Dict[str, Any]:
    params = event.get("queryStringParameters") or {}
    if isinstance(params, dict):
        return params
    return {}


def _response(status: int, payload: Any) -> Dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "no-cache",
        },
        "body": json.dumps(payload, default=str),
    }


def fetch_live_prices(games: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Live best bid/ask for each game's monitored token."""
    from src.api.clob_client import ClobPriceClient

    client = ClobPriceClient()
    out: dict[str, dict[str, Any]] = {}
    for game in games:
        token_id = game.get("monitored_token_id")
        slug = game.get("slug")
        if not token_id or not slug:
            continue
        live = client.get_bid_ask(str(token_id))
        out[str(slug)] = live
    return out


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    configure_logging()
    logger.info("JOB START dashboard-api")

    try:
        apply_secrets()
        logger.info("dashboard-api: secrets loaded")
    except Exception as e:
        logger.error("dashboard-api: FAILED to load secrets: %s", e, exc_info=True)
        return _response(500, {"error": "Failed to load secrets"})

    from src.analysis.exporter import build_dashboard, fetch_results

    params = _query_params(event or {})
    day = _parse_date(params.get("date"))
    days = _parse_days(params.get("days"))
    # Newest first: ``date`` is the day the reader selected, and the days
    # before it are the older slates the table appends while scrolling.
    day_list = _day_list(day, days)
    logger.info("dashboard-api: date=%s days=%d live=%s", day, days, params.get("live"))
    # The request id ties this log line to the CloudWatch X-Amzn-RequestId
    # header, so a browser-side error can be matched to a single
    # invocation.
    request_id = getattr(context, "aws_request_id", None)
    logger.info(
        "dashboard-api: request_id=%s method=%s path=%s params=%s",
        request_id,
        (event or {}).get("httpMethod") or (event or {}).get("requestContext", {}).get("http", {}).get("method"),
        (event or {}).get("path") or (event or {}).get("rawPath"),
        sorted(params.keys()),
    )

    try:
        logger.info("dashboard-api: building for %s (%d day(s))", day, days)
        # The finished games of the slate, so a trade whose game is over is
        # settled and shown as a win or a loss. A failure here leaves the
        # trades pending - it must not fail the page.
        #
        # A game only finishes once, so a slate's results never change:
        # a day whose slate is entirely in the past is fetched once per
        # warm invocation. The newest day is always fetched, because a
        # game may still be in progress.
        results_by_day: dict[str, list[dict[str, Any]]] = {}
        for day_key in day_list:
            if day_key == day_list[0]:
                results_by_day[day_key] = fetch_results(day_key)
            else:
                results_by_day[day_key] = _cached_results(day_key)
        logger.info(
            "dashboard-api: finished game(s) per day: %s",
            {key: len(value) for key, value in results_by_day.items()},
        )

        payload = build_dashboard(day, results=results_by_day[day])
        extra_days = []
        for day_key in day_list[1:]:
            extra = build_dashboard(
                day_key,
                results=results_by_day[day_key],
                with_listener=False,
                with_logs=False,
            )
            # Only the parts the dashboard appends; the summary and config
            # belong to the selected day.
            extra_days.append(
                {
                    "date": extra.get("date"),
                    "games": extra.get("games") or [],
                    "trades": extra.get("trades") or [],
                }
            )
        payload["extra_days"] = extra_days
        logger.info("dashboard-api: built, %d games %d trades %d logs",
                   len(payload.get("games") or []),
                   len(payload.get("trades") or []),
                   len(payload.get("logs") or []))
    except Exception as exc:  # noqa: BLE001
        logger.exception("dashboard-api: FAILED building dashboard for %s", day)
        # The body carries the reason so the browser can show it instead of
        # a bare "HTTP 500". The traceback is in the log, not the response.
        return _response(
            500,
            {
                "error": f"{type(exc).__name__}: {exc}",
                "date": day,
                "hint": "See the dashboard-api log group for the full traceback",
            },
        )

    if str(params.get("live", "")).strip() in ("1", "true", "yes"):
        logger.info("dashboard-api: fetching live prices for %d games",
                   len(payload.get("games") or []))
        try:
            live = fetch_live_prices(payload.get("games") or [])
            logger.info("dashboard-api: got live prices for %d games", len(live))
            # Rebuild with the live prices, keeping the extra days and the
            # first day's full payload (listener panel, logs, summary).
            payload = build_dashboard(day, live_prices=live, results=results_by_day[day])
            payload["extra_days"] = extra_days
        except Exception as exc:  # noqa: BLE001
            logger.warning("dashboard-api: WARNING live price fetch failed: %s", exc)
            # Continue without live prices, don't fail the whole response
    else:
        logger.info("dashboard-api: skipped live prices (not requested)")

    logger.info("dashboard-api: response size=%d bytes", len(json.dumps(payload, default=str)))
    logger.info("JOB END dashboard-api ok")
    return _response(200, payload)
