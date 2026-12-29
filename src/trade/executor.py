"""CLOB order executor for team-token markets.

Adapted from ``polymarket-trader/src/trade/executor.py``. The structural
difference for NBA moneyline markets is that the token we trade is the
*team's* token rather than the "Yes" token, so the ordering logic is
identical and only the token selection differs.

Two order shapes are used by this bot:

* the **buy** order is ``GTD``, expiring ``BUY_ORDER_EXPIRY_MINUTES`` after
  placement, so a stale trigger cannot fill hours later;
* the **recovery sell** is ``GTC`` at the original pre-game price, so it
  survives until the market resolves.

Orders are placed with the official ``polymarket-client`` SDK. The legacy
``py-clob-client-v2`` fails for this account: it signs V2 orders with the
wrong EIP-712 domain (rejected as ``invalid POLY_PROXY signature``) and,
when ``SIGNATURE_TYPE=3`` is used, sets the order signer to the funder
while the API key belongs to the EOA (rejected as ``the order signer address
has to be the address of the API KEY``). The official SDK classifies the
wallet on-chain and signs the correct EIP-712 payload for it.
"""

import logging
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, InvalidOperation
from typing import Any, Optional

from config.settings import settings

logger = logging.getLogger(__name__)

MIN_ORDER_PRICE = Decimal("0.001")
MAX_ORDER_PRICE = Decimal("0.999")


def compute_order_expiration(
    expiry_hours: float,
    now_ts: Optional[int] = None,
) -> tuple[int, str]:
    """Return (unix_expiration, order_type). GTC when expiry_hours <= 0, else GTD."""
    if expiry_hours <= 0:
        return 0, "GTC"
    now = now_ts if now_ts is not None else int(time.time())
    return now + int(expiry_hours * 3600), "GTD"


def compute_order_expiration_at(expire_at_utc: datetime) -> tuple[int, str]:
    """Return (unix_expiration, order_type) for an absolute GTD cutoff."""
    return int(expire_at_utc.timestamp()), "GTD"


class TradeExecutor:
    """Place CLOB orders for a single team token."""

    def __init__(self, dry_run: Optional[bool] = None):
        self.dry_run = settings.dry_run if dry_run is None else dry_run
        self._client = None

    def _get_client(self):
        if self._client is not None:
            return self._client

        if not settings.private_key:
            raise ValueError("PRIVATE_KEY not configured")

        from polymarket import SecureClient

        kwargs = {"private_key": settings.private_key}
        if settings.deposit_wallet_address:
            kwargs["wallet"] = settings.deposit_wallet_address
        self._client = SecureClient.create(**kwargs)
        logger.info(
            "CLOB client ready: wallet=%s wallet_type=%s signer_type=%s",
            self._client.wallet,
            self._client.wallet_type,
            self._client._ctx.signer_type,
        )
        return self._client

    def place_order(
        self,
        *,
        token_id: str,
        price: float,
        size: float,
        side: str,
        order_type_name: str,
        expiration: int,
        tick_size: str,
        neg_risk: bool,
        game_slug: str = "",
        market_id: str = "",
        team: str = "",
    ) -> dict[str, Any]:
        """Place a single order for a team token."""
        side = side.upper()
        expires_at = (
            datetime.fromtimestamp(expiration, tz=timezone.utc).isoformat()
            if expiration
            else None
        )

        if self.dry_run:
            result = {
                "dry_run": True,
                "status": "simulated",
                "side": side,
                "token_id": token_id,
                "price": price,
                "size": size,
                "market_id": market_id,
                "event_id": game_slug,
                "team": team,
                "order_type": order_type_name,
                "expiration": expiration,
                "expires_at": expires_at,
            }
            logger.info("DRY RUN %s: %s", side, result)
            return result

        safe_price = float(
            self._sanitize_order_price(
                order_price=price,
                tick_size=tick_size,
                market_id=market_id or token_id,
                side_name=side,
            )
        )

        client = self._get_client()
        signed = client.create_limit_order(
            token_id=str(token_id),
            price=str(safe_price),
            size=str(size),
            side=side,
            expiration=expiration or None,
        )
        response = client.post_order(signed)
        if hasattr(response, "ok") and not response.ok:
            raise RuntimeError(f"CLOB rejected {side} order: {response.message}")

        result = {
            "orderID": getattr(response, "order_id", None),
            "status": getattr(response, "status", None),
            "success": getattr(response, "ok", True),
        }
        logger.info("%s order placed: %s", side, result)
        return {
            "dry_run": False,
            "side": side,
            "order_id": result["orderID"],
            "status": result["status"],
            "price": safe_price,
            "size": size,
            "market_id": market_id,
            "event_id": game_slug,
            "team": team,
            "order_type": order_type_name,
            "expiration": expiration,
            "expires_at": expires_at,
            "response": result,
        }

    def buy_team(
        self,
        *,
        token_id: str,
        price: float,
        size: float,
        tick_size: str,
        neg_risk: bool,
        expiry_minutes: Optional[int] = None,
        game_slug: str = "",
        market_id: str = "",
        team: str = "",
    ) -> dict[str, Any]:
        """Buy `size` shares of a team token with a GTD order."""
        minutes = settings.buy_order_expiry_minutes if expiry_minutes is None else expiry_minutes
        expiration, order_type_name = compute_order_expiration(minutes / 60.0)
        return self.place_order(
            token_id=token_id,
            price=price,
            size=size,
            side="BUY",
            order_type_name=order_type_name,
            expiration=expiration,
            tick_size=tick_size,
            neg_risk=neg_risk,
            game_slug=game_slug,
            market_id=market_id,
            team=team,
        )

    def sell_team(
        self,
        *,
        token_id: str,
        price: float,
        size: float,
        tick_size: str,
        neg_risk: bool,
        expiry_hours: Optional[float] = None,
        game_slug: str = "",
        market_id: str = "",
        team: str = "",
    ) -> dict[str, Any]:
        """Sell `size` shares of a team token. GTC when expiry_hours <= 0."""
        hours = settings.sell_order_expiry_hours if expiry_hours is None else expiry_hours
        expiration, order_type_name = compute_order_expiration(hours)
        return self.place_order(
            token_id=token_id,
            price=price,
            size=size,
            side="SELL",
            order_type_name=order_type_name,
            expiration=expiration,
            tick_size=tick_size,
            neg_risk=neg_risk,
            game_slug=game_slug,
            market_id=market_id,
            team=team,
        )

    def get_order(self, order_id: str) -> Optional[dict[str, Any]]:
        """Fetch a single order by id, or None when unavailable."""
        if not order_id:
            return None
        try:
            client = self._get_client()
            order = client.get_order(order_id=order_id)
            if order is None:
                return None
            if hasattr(order, "model_dump"):
                return order.model_dump(mode="json")
            if isinstance(order, dict):
                return order
            return None
        except Exception as exc:
            logger.warning("Failed to fetch order %s: %s", order_id, exc)
            return None

    def _sanitize_order_price(
        self,
        *,
        order_price: float,
        tick_size: str,
        market_id: str,
        side_name: str,
    ) -> float:
        """Clamp to the valid range and round down to the market's tick size."""
        raw = Decimal(str(order_price))
        step = self._parse_tick_size(tick_size)
        adjusted = max(MIN_ORDER_PRICE, min(MAX_ORDER_PRICE, raw))
        ticks = (adjusted / step).to_integral_value(rounding=ROUND_DOWN)
        normalized = ticks * step
        normalized = max(MIN_ORDER_PRICE, min(MAX_ORDER_PRICE, normalized))
        normalized_f = float(normalized)
        if abs(normalized_f - order_price) > 1e-12:
            logger.info(
                "Adjusted %s price for market %s from %.6f to %.6f (tick=%s, range=0.001-0.999)",
                side_name,
                market_id,
                order_price,
                normalized_f,
                step,
            )
        return normalized_f

    @staticmethod
    def _parse_tick_size(tick_size: str) -> Decimal:
        try:
            parsed = Decimal(str(tick_size))
        except (InvalidOperation, TypeError, ValueError):
            return Decimal("0.001")
        if parsed <= 0:
            return Decimal("0.001")
        return parsed
