"""Lambda handler: dashboard API.

Serves the dashboard payload as JSON. The browser never sees AWS
credentials - it calls this through API Gateway.

Query parameters:
    ``date``   - the ET date, YYYY-MM-DD. Defaults to today.
    ``live``   - ``1`` to fetch live CLOB prices for mark-to-market.

The ``date`` is an **ET** date because that is what the DynamoDB
``DATE#<day>`` partitions and the Polymarket event slugs are keyed on. The
dashboard's date picker works in HKT and converts before it calls the API,
so the two never disagree.
"""

import json
import logging
from datetime import datetime
from typing import Any, Dict
from zoneinfo import ZoneInfo

from lambda_handlers.common import apply_secrets, configure_logging

logger = logging.getLogger(__name__)


def _parse_date(raw: Any) -> str:
    if raw:
        try:
            return datetime.strptime(str(raw), "%Y-%m-%d").date().isoformat()
        except ValueError:
            pass
    return datetime.now(ZoneInfo("America/New_York")).date().isoformat()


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
    logger.info("dashboard-api: date=%s live=%s", day, params.get("live"))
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
        logger.info("dashboard-api: building for %s", day)
        # The finished games of the slate, so a trade whose game is over is
        # settled and shown as a win or a loss. A failure here leaves the
        # trades pending - it must not fail the page.
        results = fetch_results(day)
        logger.info("dashboard-api: %d finished game(s) for %s", len(results), day)
        payload = build_dashboard(day, results=results)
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
            payload = build_dashboard(day, live_prices=live, results=results)
        except Exception as exc:  # noqa: BLE001
            logger.warning("dashboard-api: WARNING live price fetch failed: %s", exc)
            # Continue without live prices, don't fail the whole response
    else:
        logger.info("dashboard-api: skipped live prices (not requested)")

    logger.info("dashboard-api: response size=%d bytes", len(json.dumps(payload, default=str)))
    logger.info("JOB END dashboard-api ok")
    return _response(200, payload)
