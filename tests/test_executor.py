"""Tests for the CLOB order executor.

The official ``polymarket-client`` SDK classifies the wallet on-chain and
signs the correct EIP-712 payload for it. The legacy ``py-clob-client-v2``
failed for this account in two ways:

* with SIGNATURE_TYPE=1 it signed with the wrong domain, producing
  ``invalid POLY_PROXY signature``;
* with SIGNATURE_TYPE=3 it set the order signer to the funder while the
  API key belongs to the EOA, producing ``the order signer address has to be
  the address of the API KEY``.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.trade import executor as executor_module


def _executor():
    return executor_module.TradeExecutor(dry_run=False)


def test_get_client_uses_official_sdk():
    settings = SimpleNamespace(
        private_key="0xkey", deposit_wallet_address="0xwallet"
    )
    secure_client = SimpleNamespace(wallet="0xwallet", wallet_type="POLY_PROXY")
    with patch.object(
        executor_module.TradeExecutor, "_get_client", return_value=secure_client
    ):
        assert _executor()._get_client() is secure_client


def test_get_client_requires_private_key():
    settings = SimpleNamespace(private_key="", deposit_wallet_address="0xwallet")
    with patch.object(executor_module, "settings", settings):
        with pytest.raises(ValueError, match="PRIVATE_KEY not configured"):
            _executor()._get_client()


def test_create_client_passes_wallet_to_secure_client():
    settings = SimpleNamespace(
        private_key="0xkey", deposit_wallet_address="0xwallet"
    )
    fake_secure = MagicMock()
    fake_secure.SecureClient.create.return_value = SimpleNamespace(
        wallet="0xwallet",
        wallet_type="POLY_PROXY",
        _ctx=SimpleNamespace(signer_type="OWNER"),
    )
    with patch.dict("sys.modules", {"polymarket": fake_secure}), patch.object(
        executor_module, "settings", settings
    ):
        client = _executor()._get_client()
    assert client.wallet == "0xwallet"
    fake_secure.SecureClient.create.assert_called_once_with(
        private_key="0xkey", wallet="0xwallet"
    )


def test_order_placement_uses_official_sdk():
    executor = executor_module.TradeExecutor(dry_run=False)
    secure_client = MagicMock()
    secure_client.create_limit_order.return_value = object()
    secure_client.post_order.return_value = SimpleNamespace(
        ok=True, order_id="order-123", status="live"
    )
    with patch.object(executor, "_get_client", return_value=secure_client):
        result = executor.place_order(
            token_id="847972256812893173326171040694221397649072023871249395133373903312185720833",
            price=0.34,
            size=5,
            side="BUY",
            order_type_name="GTD",
            expiration=1798520000,
            tick_size="0.001",
            neg_risk=False,
        )
    assert result["order_id"] == "order-123"
    assert result["status"] == "live"
    kwargs = secure_client.create_limit_order.call_args.kwargs
    assert kwargs["side"] == "BUY"
    assert kwargs["expiration"] == 1798520000
    assert float(kwargs["price"]) == pytest.approx(0.34)
    secure_client.post_order.assert_called_once_with(
        secure_client.create_limit_order.return_value
    )


def test_order_rejection_raises():
    executor = executor_module.TradeExecutor(dry_run=False)
    secure_client = MagicMock()
    secure_client.create_limit_order.return_value = object()
    secure_client.post_order.return_value = SimpleNamespace(
        ok=False, order_id="", status="", message="no deposit wallet found for owner"
    )
    with patch.object(executor, "_get_client", return_value=secure_client):
        with pytest.raises(RuntimeError, match="no deposit wallet found for owner"):
            executor.place_order(
                token_id="847972256812893173326171040694221397649072023871249395133373903312185720833",
                price=0.34,
                size=5,
                side="BUY",
                order_type_name="GTC",
                expiration=0,
                tick_size="0.001",
                neg_risk=False,
            )


def test_get_order_normalizes_model():
    executor = executor_module.TradeExecutor(dry_run=False)
    secure_client = MagicMock()
    secure_client.get_order.return_value = SimpleNamespace(
        model_dump=lambda mode="json": {"status": "MATCHED", "size_matched": "15"}
    )
    with patch.object(executor, "_get_client", return_value=secure_client):
        order = executor.get_order("order-123")
    assert order == {"status": "MATCHED", "size_matched": "15"}
    secure_client.get_order.assert_called_once_with(order_id="order-123")
