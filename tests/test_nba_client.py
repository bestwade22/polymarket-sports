"""Tests for the API Ninjas / ESPN client.

The ESPN scoreboard is the fallback for the live score, and its payload
shape is not stable: ``status.period`` is a nested dict in some responses
and a plain integer in others, and the competitors live on the competition
in the older payloads and on the event in the newer ones.
"""

from typing import Any

from src.api.nba_client import NbaClient


class FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, payload: Any):
        self.payload = payload
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, params: Any = None, **kwargs: Any) -> FakeResponse:
        self.calls.append((url, params or {}))
        return FakeResponse(self.payload)


def _espn_payload(period: Any, competitors_on: str = "competition") -> dict[str, Any]:
    competitors = [
        {"homeAway": "home", "score": "110"},
        {"homeAway": "away", "score": "105"},
    ]
    event: dict[str, Any] = {"id": "401909994"}
    competition: dict[str, Any] = {
        "id": "401909994",
        "status": {
            "period": period,
            "displayClock": "12:00",
            "type": {"description": "Final"},
        },
    }
    if competitors_on == "competition":
        competition["competitors"] = competitors
    else:
        event["competitors"] = competitors
    event["competitions"] = [competition]
    return {"events": [event]}


def test_espn_period_as_a_dict_is_read():
    client = NbaClient(api_key="test")
    client.session = FakeSession(_espn_payload({"number": 3}))

    scores = client.fetch_espn_scores("nba")

    assert scores["401909994"]["period"] == 3
    assert scores["401909994"]["home_score"] == "110"
    assert scores["401909994"]["away_score"] == "105"


def test_espn_period_as_an_integer_is_read():
    """ESPN sends ``status.period`` as a plain int in some responses."""
    client = NbaClient(api_key="test")
    client.session = FakeSession(_espn_payload(4))

    scores = client.fetch_espn_scores("nba")

    assert scores["401909994"]["period"] == 4


def test_espn_competitors_on_the_event_are_read():
    client = NbaClient(api_key="test")
    client.session = FakeSession(_espn_payload(2, competitors_on="event"))

    scores = client.fetch_espn_scores("nba")

    assert scores["401909994"]["home_score"] == "110"


def test_an_empty_espn_payload_yields_no_scores():
    client = NbaClient(api_key="test")
    client.session = FakeSession({"events": []})

    assert client.fetch_espn_scores("nba") == {}


# --- the ESPN fallback is per game -------------------------------------------


def _ninjas_games(period: Any, status: str = "in_progress") -> list[dict[str, Any]]:
    return [
        {
            "game_id": "401909994",
            "status": status,
            "period": period,
            "clock": None,
            "home_score": "110",
            "away_score": "105",
        }
    ]


def test_espn_fills_in_a_missing_period_for_a_live_game():
    # API Ninjas reported the game as live but with no period. The ESPN
    # fallback used to be per-slate: it only ran when *no* game was live,
    # so one game with period=None left every game without a period.
    client = NbaClient(api_key="test")
    client.fetch_games = lambda league="nba": _ninjas_games(None)  # type: ignore[assignment]
    client.fetch_espn_scores = lambda league="nba": {  # type: ignore[assignment]
        "401909994": {"period": 3, "clock": "4:12"}
    }

    scores = client.fetch_live_score("nba")

    assert scores["401909994"]["period"] == 3
    assert scores["401909994"]["clock"] == "4:12"


def test_espn_is_the_primary_score_source():
    # The scoreboard poll is the biggest API Ninjas consumer, so ESPN is
    # asked first - and API Ninjas is not called for a game ESPN already
    # reported.
    client = NbaClient(api_key="test")
    client.fetch_espn_scores = lambda league="nba": {  # type: ignore[assignment]
        "401909994": {"period": 2, "clock": "3:00"}
    }

    def _should_not_run(league="nba"):
        raise AssertionError("API Ninjas should not be consulted")

    client.fetch_games = _should_not_run  # type: ignore[assignment]

    scores = client.fetch_live_score("nba")

    assert scores["401909994"]["period"] == 2


def test_api_ninjas_fills_in_a_game_espn_did_not_report():
    client = NbaClient(api_key="test")
    client.fetch_espn_scores = lambda league="nba": {}  # type: ignore[assignment]
    client.fetch_games = lambda league="nba": _ninjas_games(2)  # type: ignore[assignment]

    scores = client.fetch_live_score("nba")

    assert scores["401909994"]["period"] == 2
    assert scores["401909994"]["source"] == "api_ninjas"


def test_api_ninjas_does_not_overwrite_an_espn_score():
    client = NbaClient(api_key="test")
    client.fetch_espn_scores = lambda league="nba": {  # type: ignore[assignment]
        "401909994": {"period": 4, "clock": "1:00"}
    }
    client.fetch_games = lambda league="nba": _ninjas_games(2)  # type: ignore[assignment]

    scores = client.fetch_live_score("nba")

    assert scores["401909994"]["period"] == 4


def test_espn_is_still_used_when_no_game_is_live_at_all():
    client = NbaClient(api_key="test")
    client.fetch_games = lambda league="nba": []  # type: ignore[assignment]
    client.fetch_espn_scores = lambda league="nba": {  # type: ignore[assignment]
        "401909994": {"period": 3, "clock": "4:12"}
    }

    scores = client.fetch_live_score("nba")

    assert scores["401909994"]["period"] == 3

