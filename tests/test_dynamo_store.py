"""Tests for the DynamoDB single-table store."""

from typing import Any

import boto3
import pytest
from moto import mock_aws

from config.settings import settings
from src.api.dynamo_store import DynamoStore, game_pk

TABLE = "SportsBotStateTest"


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> DynamoStore:
    # The local dev stack points at a moto server; unit tests use moto in-process.
    monkeypatch.setattr(settings, "dynamodb_endpoint_url", "")
    with mock_aws():
        dynamo = boto3.client("dynamodb", region_name=settings.aws_region)
        dynamo.create_table(
            TableName=TABLE,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
                {"AttributeName": "gsi1pk", "AttributeType": "S"},
                {"AttributeName": "gsi1sk", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "GSI1",
                    "KeySchema": [
                        {"AttributeName": "gsi1pk", "KeyType": "HASH"},
                        {"AttributeName": "gsi1sk", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield DynamoStore(table_name=TABLE)


def _game_meta(slug: str = "nba-phi-bkn-2026-11-16") -> dict[str, Any]:
    return {
        "slug": slug,
        "away_abbr": "PHI",
        "home_abbr": "BKN",
        "tipoff_ts": 1794875400,
        "gsi1pk": "DATE#2026-11-16",
        "gsi1sk": "1794875400",
        "status": "scheduled",
    }


def test_put_and_get_game(store: DynamoStore):
    store.put_game("nba-phi-bkn-2026-11-16", _game_meta())
    game = store.get_game("nba-phi-bkn-2026-11-16")
    assert game is not None
    assert game["away_abbr"] == "PHI"
    assert game["pk"] == game_pk("nba-phi-bkn-2026-11-16")
    assert game["sk"] == "META"


class TestRetention:
    """Each item class carries its own TTL, and 0 means keep forever."""

    def test_the_slate_is_kept_forever_by_default(self, store: DynamoStore):
        store.put_game("nba-phi-bkn-2026-11-16", _game_meta())
        game = store.get_game("nba-phi-bkn-2026-11-16")
        # No expires_at at all - DynamoDB's TTL cannot delete it.
        assert "expires_at" not in game

    def test_the_log_lines_expire_on_their_own_clock(self, store: DynamoStore):
        store.put_game("nba-phi-bkn-2026-11-16", _game_meta())
        store.put_log("nba-phi-bkn-2026-11-16", "armed", {"x": 1})
        logs = store.get_logs("nba-phi-bkn-2026-11-16")
        assert logs
        assert "expires_at" in logs[0]

    def test_the_daily_batch_expires_quickly(self, store: DynamoStore):
        store.put_daily_batch("2026-11-16", {"game_count": 1})
        batch = store.get_daily_batch("2026-11-16")
        assert "expires_at" in batch

    def test_a_positive_slate_retention_adds_the_ttl(
        self, store: DynamoStore, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(settings, "slate_retention_days", 14)
        store.put_game("nba-phi-bkn-2026-11-16", _game_meta())
        game = store.get_game("nba-phi-bkn-2026-11-16")
        assert "expires_at" in game

    def test_a_stale_ttl_is_removed_when_the_slate_is_kept_forever(
        self, store: DynamoStore, monkeypatch: pytest.MonkeyPatch
    ):
        # An item written under a TTL, then written again after the retention
        # class changed to "keep forever", must not keep the old expires_at -
        # DynamoDB would still delete it.
        monkeypatch.setattr(settings, "slate_retention_days", 14)
        store.put_game("nba-phi-bkn-2026-11-16", _game_meta())
        assert "expires_at" in store.get_game("nba-phi-bkn-2026-11-16")

        monkeypatch.setattr(settings, "slate_retention_days", 0)
        store.update_game("nba-phi-bkn-2026-11-16", {"status": "armed"})
        game = store.get_game("nba-phi-bkn-2026-11-16")
        assert "expires_at" not in game
        assert game["status"] == "armed"

    def test_the_scale_record_is_kept_forever(
        self, store: DynamoStore, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(settings, "slate_retention_days", 14)
        store.record_scale("2026-11-16", desired=1, ts=1794875400)
        assert "expires_at" in store.get_scale_record("2026-11-16")

        monkeypatch.setattr(settings, "slate_retention_days", 0)
        store.record_scale("2026-11-16", desired=0, ts=1794880000)
        record = store.get_scale_record("2026-11-16")
        assert "expires_at" not in record
        assert int(record["scale_down_at"]) == 1794880000


def test_update_game_merges_fields(store: DynamoStore):
    store.put_game("nba-phi-bkn-2026-11-16", _game_meta())
    store.update_game("nba-phi-bkn-2026-11-16", {"status": "armed", "pre_game_mid": 0.68})
    game = store.get_game("nba-phi-bkn-2026-11-16")
    assert game["status"] == "armed"
    assert float(game["pre_game_mid"]) == 0.68
    # untouched fields survive
    assert game["away_abbr"] == "PHI"


def test_claim_trigger_only_succeeds_once(store: DynamoStore):
    store.put_game("nba-phi-bkn-2026-11-16", _game_meta())
    assert store.claim_trigger("nba-phi-bkn-2026-11-16", claimed_at=1000) is True
    assert store.claim_trigger("nba-phi-bkn-2026-11-16", claimed_at=1001) is False
    game = store.get_game("nba-phi-bkn-2026-11-16")
    assert int(game["triggered_at"]) == 1000


def test_put_and_get_schedule_window(store: DynamoStore):
    window = {
        "start_ts": 1794873600,
        "end_ts": 1794891600,
        "first_start_ts": 1794875400,
        "last_start_ts": 1794883800,
        "game_count": 2,
    }
    store.put_schedule_window("2026-11-16", window)
    stored = store.get_schedule_window("2026-11-16")
    assert stored is not None
    assert int(stored["start_ts"]) == 1794873600
    assert int(stored["end_ts"]) == 1794891600
    assert stored["sk"] == "WINDOW"
    assert stored["pk"] == "DATE#2026-11-16"


def test_get_schedule_window_missing_returns_none(store: DynamoStore):
    assert store.get_schedule_window("2026-11-16") is None


def test_claim_game_state_sets_field_once(store: DynamoStore):
    store.put_game("nba-phi-bkn-2026-11-16", _game_meta())
    assert store.claim_game_state("nba-phi-bkn-2026-11-16", "monitored_token", "tok") is True
    assert store.claim_game_state("nba-phi-bkn-2026-11-16", "monitored_token", "other") is False
    game = store.get_game("nba-phi-bkn-2026-11-16")
    assert game["monitored_token"] == "tok"


def test_put_trade_and_get_trades(store: DynamoStore):
    store.put_game("nba-phi-bkn-2026-11-16", _game_meta())
    store.put_trade("nba-phi-bkn-2026-11-16", {"side": "BUY", "price": 0.3, "size": 5}, trade_id="t1")
    store.put_trade("nba-phi-bkn-2026-11-16", {"side": "SELL", "price": 0.68, "size": 5}, trade_id="t2")
    trades = store.get_trades("nba-phi-bkn-2026-11-16")
    assert len(trades) == 2
    assert trades[0]["side"] == "BUY"
    assert trades[0]["trade_id"] == "t1"


def test_put_log_and_get_logs(store: DynamoStore):
    store.put_game("nba-phi-bkn-2026-11-16", _game_meta())
    store.put_log("nba-phi-bkn-2026-11-16", "armed game", {"token": "tok"})
    logs = store.get_logs("nba-phi-bkn-2026-11-16")
    assert len(logs) == 1
    assert logs[0]["message"] == "armed game"
    assert logs[0]["fields"]["token"] == "tok"


def test_daily_batch_round_trip(store: DynamoStore):
    store.put_daily_batch("2026-11-16", {"game_count": 3, "games": ["a", "b"]})
    batch = store.get_daily_batch("2026-11-16")
    assert batch["game_count"] == 3
    assert batch["games"] == ["a", "b"]


def test_get_games_for_date_uses_gsi1(store: DynamoStore):
    store.put_game("nba-phi-bkn-2026-11-16", _game_meta())
    items = store.get_games_for_date("2026-11-16")
    assert any(i["sk"] == "META" for i in items)


def test_scan_scheduled_and_armed_games(store: DynamoStore):
    store.put_game("nba-phi-bkn-2026-11-16", _game_meta())
    store.update_game("nba-phi-bkn-2026-11-16", {"status": "armed"})
    assert len(store.scan_scheduled_games()) == 0
    armed = store.scan_armed_games()
    assert len(armed) == 1
    assert armed[0]["slug"] == "nba-phi-bkn-2026-11-16"


def test_nested_structures_are_serialised(store: DynamoStore):
    store.put_game(
        "nba-phi-bkn-2026-11-16",
        {**_game_meta(), "teams": {"away": {"abbr": "PHI", "name": "76ers"}}},
    )
    game = store.get_game("nba-phi-bkn-2026-11-16")
    assert game["teams"]["away"]["abbr"] == "PHI"


class TestListenerHealthRecord:
    """The listener's health record round-trips through DynamoDB."""

    def test_the_health_record_is_written_and_read_back(self, store: DynamoStore):
        store.put_listener_health(
            "2026-11-16",
            {
                "state": "running",
                "started_ts": 1794875400,
                "last_heartbeat_ts": 1794875500,
                "last_message": "Heartbeat: 1 armed game(s)",
                "armed_count": 1,
                "token_count": 2,
                "pid": 42,
                "messages": [{"ts": 1794875500, "message": "Heartbeat"}],
            },
        )
        health = store.get_listener_health("2026-11-16")
        assert health["state"] == "running"
        assert int(health["last_heartbeat_ts"]) == 1794875500
        assert int(health["armed_count"]) == 1
        assert health["messages"][0]["message"] == "Heartbeat"

    def test_a_missing_health_record_is_none(self, store: DynamoStore):
        assert store.get_listener_health("2026-11-16") is None


class TestScaleRecord:
    """The scaler's scale-up / scale-down record."""

    def test_the_scale_up_is_recorded(self, store: DynamoStore):
        store.record_scale("2026-11-16", desired=1, ts=1794875400)
        record = store.get_scale_record("2026-11-16")
        assert int(record["scale_up_at"]) == 1794875400
        assert int(record["desired_count"]) == 1

    def test_the_first_scale_up_is_kept(self, store: DynamoStore):
        store.record_scale("2026-11-16", desired=1, ts=1794875400)
        store.record_scale("2026-11-16", desired=1, ts=1794876000)
        record = store.get_scale_record("2026-11-16")
        assert int(record["scale_up_at"]) == 1794875400
        # The last touch is still tracked separately.
        assert int(record["last_scale_ts"]) == 1794876000

    def test_the_scale_down_is_recorded_after_a_scale_up(self, store: DynamoStore):
        store.record_scale("2026-11-16", desired=1, ts=1794875400)
        store.record_scale("2026-11-16", desired=0, ts=1794880000)
        record = store.get_scale_record("2026-11-16")
        assert int(record["scale_down_at"]) == 1794880000

    def test_a_scale_down_before_any_scale_up_is_ignored(self, store: DynamoStore):
        # The scale job re-asserts a desired count of 0 every five minutes
        # before the window opens. That must not look like a scale-down.
        store.record_scale("2026-11-16", desired=0, ts=1794880000)
        assert store.get_scale_record("2026-11-16") is None

    def test_the_first_scale_down_is_kept(self, store: DynamoStore):
        store.record_scale("2026-11-16", desired=1, ts=1794875400)
        store.record_scale("2026-11-16", desired=0, ts=1794880000)
        store.record_scale("2026-11-16", desired=0, ts=1794880500)
        record = store.get_scale_record("2026-11-16")
        assert int(record["scale_down_at"]) == 1794880000


class TestUpdateExpressionSyntax:
    """The UpdateExpression must be valid DynamoDB syntax.

    ``moto`` does not validate the expression grammar - it accepts things
    real DynamoDB rejects - so these tests assert the shape of the
    expression directly. A comma before ``REMOVE`` produces::

        ValidationException: Invalid UpdateExpression: Syntax error;
        token: "REMOVE", near: ", REMOVE #ttl_attr"
    """

    @staticmethod
    def _capture(store: DynamoStore, monkeypatch: pytest.MonkeyPatch) -> list:
        """Capture the UpdateExpression of every update_item call."""
        captured: list = []
        real = store.client.update_item

        def _spy(**kwargs):
            captured.append(kwargs["UpdateExpression"])
            return real(**kwargs)

        monkeypatch.setattr(store.client, "update_item", _spy)
        return captured

    def test_the_scale_record_uses_a_valid_expression(
        self, store: DynamoStore, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(settings, "slate_retention_days", 0)
        captured = self._capture(store, monkeypatch)

        store.record_scale("2026-11-16", desired=1, ts=1794875400)

        assert captured
        for expression in captured:
            assert ", REMOVE" not in expression
            # REMOVE is its own clause, separated by a space from SET.
            assert " REMOVE " in expression

    def test_the_game_update_uses_a_valid_expression(
        self, store: DynamoStore, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(settings, "slate_retention_days", 0)
        store.put_game("nba-phi-bkn-2026-11-16", _game_meta())
        captured = self._capture(store, monkeypatch)

        store.update_game("nba-phi-bkn-2026-11-16", {"status": "triggered"})

        assert captured
        for expression in captured:
            assert ", REMOVE" not in expression
            assert " REMOVE " in expression
