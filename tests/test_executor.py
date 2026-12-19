"""Tests for the CLOB client setup in TradeExecutor.

The signature type is the piece that decides how an order is signed, so a
wrong value is the difference between a working order and a CLOB rejection
("invalid POLY_PROXY signature", "invalid signature"). These tests pin the
two failure modes that were fixed:

* an unknown SIGNATURE_TYPE must fail loudly instead of silently signing
  as type 1;
* POLY_1271 (deposit wallet) must not be refused by the signer check, since
  its order signer is the funder, not the EOA.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.trade import executor as executor_module


class FakeBuilder:
    def __init__(self, order_signer: str):
        self._order_signer = order_signer

    def _v2_order_signer(self) -> str:
        return self._order_signer


class FakeClient:
    def __init__(self, api_signer: str, order_signer: str):
        self.signer = SimpleNamespace(address=lambda: api_signer)
        self.builder = FakeBuilder(order_signer)


def _executor():
    return executor_module.TradeExecutor(dry_run=False)


def _patch_client(sig_map: dict, api_signer: str, order_signer: str):
    """Patch the SDK import and the client constructor used by _get_client."""
    fake_client = FakeClient(api_signer, order_signer)

    class FakeClobClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.signer = fake_client.signer
            self.builder = fake_client.builder

        def create_or_derive_api_key(self):
            return object()

    def fake_import():
        return "v2", FakeClobClient, None, None, None, None, None, sig_map

    return patch.object(executor_module, "_import_clob", fake_import), patch.object(
        executor_module, "CLOB_HOST", "https://clob.example"
    )


def test_unknown_signature_type_fails_loudly():
    settings = SimpleNamespace(
        private_key="0xkey", signature_type=7, deposit_wallet_address="0xwallet"
    )
    p1, p2 = _patch_client({0: "EOA", 1: "PROXY", 2: "SAFE", 3: "1271"}, "0xa", "0xa")
    with p1, p2, patch.object(executor_module, "settings", settings):
        with pytest.raises(ValueError, match="Unsupported SIGNATURE_TYPE=7"):
            _executor()._get_client()


def test_poly_1271_is_not_refused_by_the_signer_check():
    settings = SimpleNamespace(
        private_key="0xkey", signature_type=3, deposit_wallet_address="0xwallet"
    )
    p1, p2 = _patch_client({0: "EOA", 1: "PROXY", 2: "SAFE", 3: "1271"}, "0xkeyaddr", "0xwallet")
    with p1, p2, patch.object(executor_module, "settings", settings):
        client = _executor()._get_client()
    assert client is not None


def test_proxy_mismatch_still_fails_fast():
    settings = SimpleNamespace(
        private_key="0xkey", signature_type=1, deposit_wallet_address="0xwallet"
    )
    p1, p2 = _patch_client({0: "EOA", 1: "PROXY", 2: "SAFE", 3: "1271"}, "0xkeyaddr", "0xwallet")
    with p1, p2, patch.object(executor_module, "settings", settings):
        with pytest.raises(ValueError, match="Order signer address does not match"):
            _executor()._get_client()
