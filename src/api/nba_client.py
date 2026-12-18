"""NBA schedule, standings and live-score client.

Primary source: the API Ninjas basketball API.

* ``GET /v1/basketballgames?league=nba`` - the schedule. Each game carries
  ``start_time`` in UTC, ``home_team`` / ``away_team`` objects with an
  ``abbreviation``, a ``status`` and, once live, ``period`` / ``clock`` and
  the scores.
* ``GET /v1/basketballstandings?league=nba`` - one row per team with
  ``wins``, ``losses``, ``win_pct``, ``streak``, ``last_10``, ``home_record``,
  ``away_record``, ``conference_rank`` and ``point_differential``.

Fallback for live scores: the public ESPN scoreboard API, used when API
Ninjas has no live state for a game.
"""

import logging
from datetime import date, datetime, timezone
from typing import Any, Optional

import requests

from config.settings import API_NINJAS_BASE, ESPN_SCOREBOARD_URL, settings
from src.utils.market_parser import parse_float

logger = logging.getLogger(__name__)


def _iso_to_utc(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _team_ref(team: Any) -> dict[str, Any]:
    """Normalise an API Ninjas team object."""
    if not isinstance(team, dict):
        return {"name": "", "abbreviation": "", "team_id": ""}
    return {
        "name": str(team.get("name") or "").strip(),
        "abbreviation": str(team.get("abbreviation") or "").strip().lower(),
        "team_id": str(team.get("team_id") or "").strip(),
    }


# The status values that mean "the game is over".
#
# API Ninjas reports ``final`` for a completed game. ESPN's *description*
# is "Final", but the state is the reliable field, so the state is used
# when it is present and the description is the fallback.
_FINAL_STATUSES = {"final", "finished", "completed", "post", "ended"}
_FINAL_DETAIL_STATUSES = {"final", "final/ot", "final/overtime", "after ot", "ended"}


def _is_final_status(status: Any, detail: Any = None) -> bool:
    """Whether a game status means the game is over.

    Both the status and the human-readable detail are checked, because the
    two sources spell it differently: API Ninjas uses ``final``, ESPN's
    description is ``Final`` and ESPN's state is ``post``.
    """
    for value in (status, detail):
        text = str(value or "").strip().lower()
        if not text:
            continue
        if text in _FINAL_STATUSES or text in _FINAL_DETAIL_STATUSES:
            return True
    return False


class NbaClient:
    """Read NBA schedule and standings."""

    def __init__(self, api_key: Optional[str] = None, base_url: str = API_NINJAS_BASE):
        self.api_key = api_key if api_key is not None else settings.api_ninjas_key
        self.base_url = base_url.rstrip("/")
        self.timeout = 30
        self.session = requests.Session()

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise ValueError("API_NINJAS_KEY not configured")
        return {"X-Api-Key": self.api_key}

    # --- schedule ----------------------------------------------------------

    def fetch_games(
        self,
        league: str = "nba",
        target_date: Optional[date] = None,
    ) -> list[dict[str, Any]]:
        """Games for a league, normalised.

        When ``target_date`` is given the request is filtered to that ET
        schedule date. This matters: the *unfiltered* endpoint returns only a
        narrow default window (the current slate), so a fetch for a future
        day silently comes back empty. Filtering by date is the only way to
        pull a specific day's games.

        With no ``target_date`` the unfiltered call is made, which is what
        the live-score lookups want (they need whatever is in progress now).
        """
        params: dict[str, Any] = {"league": league}
        if target_date is not None:
            params["date"] = target_date.isoformat()
        payload: Any = None
        try:
            resp = self.session.get(
                f"{self.base_url}/basketballgames",
                params=params,
                headers=self._headers(),
                timeout=self.timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
        except requests.RequestException as exc:
            logger.warning("API Ninjas games fetch failed: %s", exc)
        except ValueError as exc:
            logger.warning("API Ninjas games response was not JSON: %s", exc)

        if payload is not None and not isinstance(payload, list):
            logger.warning("API Ninjas games returned %s, expected a list", type(payload))
            payload = None

        games = [
            self._normalise_game(g) for g in (payload or []) if isinstance(g, dict)
        ]
        games.sort(key=lambda g: g.get("start_time") or "")
        logger.info(
            "API Ninjas returned %d NBA games%s",
            len(games),
            f" for {target_date.isoformat()}" if target_date is not None else "",
        )
        # An empty answer is not proof there are no games: the API also
        # returns nothing when its quota is exhausted (a 400 with an error
        # body) or the date is rejected. ESPN is asked instead, so a
        # quota outage does not silently zero the whole day.
        if not games and target_date is not None:
            espn = self.fetch_espn_schedule(league, target_date)
            if espn:
                logger.warning(
                    "API Ninjas returned no games for %s; using %d from ESPN",
                    target_date.isoformat(),
                    len(espn),
                )
                return espn
        return games

    def fetch_todays_games(self, league: str = "nba") -> list[dict[str, Any]]:
        """Alias for :meth:`fetch_games`."""
        return self.fetch_games(league)

    @staticmethod
    def _normalise_game(raw: dict[str, Any]) -> dict[str, Any]:
        home = _team_ref(raw.get("home_team"))
        away = _team_ref(raw.get("away_team"))
        start = _iso_to_utc(raw.get("start_time"))
        venue = raw.get("venue") if isinstance(raw.get("venue"), dict) else {}
        return {
            "game_id": str(raw.get("game_id") or ""),
            "league": raw.get("league"),
            "season": raw.get("season"),
            "season_type": raw.get("season_type"),
            "date": raw.get("date"),
            "start_time": start.isoformat() if start else None,
            "start_ts": int(start.timestamp()) if start else None,
            "status": raw.get("status"),
            "status_detail": raw.get("status_detail"),
            "period": raw.get("period"),
            "clock": raw.get("clock"),
            "home_team": home,
            "away_team": away,
            "home_score": raw.get("home_score"),
            "away_score": raw.get("away_score"),
            "venue_name": venue.get("name"),
            "venue_city": venue.get("city"),
            "neutral_site": bool(raw.get("neutral_site")),
        }

    # --- standings ---------------------------------------------------------

    def fetch_standings(self, league: str = "nba") -> dict[str, dict[str, Any]]:
        """Standings keyed by lower-case team abbreviation."""
        try:
            resp = self.session.get(
                f"{self.base_url}/basketballstandings",
                params={"league": league},
                headers=self._headers(),
                timeout=self.timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
        except (requests.RequestException, ValueError) as exc:
            logger.warning("API Ninjas standings fetch failed: %s", exc)
            return {}

        if not isinstance(payload, list):
            logger.warning("API Ninjas standings returned %s, expected a list", type(payload))
            return {}

        table: dict[str, dict[str, Any]] = {}
        for row in payload:
            if not isinstance(row, dict):
                continue
            team = _team_ref(row.get("team"))
            abbr = team["abbreviation"]
            if not abbr:
                continue
            table[abbr] = {
                "team_id": team["team_id"],
                "name": team["name"],
                "abbreviation": abbr,
                "wins": row.get("wins"),
                "losses": row.get("losses"),
                "win_pct": parse_float(row.get("win_pct")),
                "games_played": row.get("games_played"),
                "streak": row.get("streak"),
                "last_10": row.get("last_10"),
                "home_record": row.get("home_record"),
                "away_record": row.get("away_record"),
                "conference": row.get("conference"),
                "conference_record": row.get("conference_record"),
                "conference_rank": row.get("conference_rank"),
                "division": row.get("division"),
                "league_rank": row.get("league_rank"),
                "point_differential": row.get("point_differential"),
                "points_for": row.get("points_for"),
                "points_against": row.get("points_against"),
            }
        logger.info("API Ninjas returned standings for %d teams", len(table))
        return table

    # --- live scores -------------------------------------------------------

    def fetch_live_score(self, league: str = "nba") -> dict[str, dict[str, Any]]:
        """Live score for every in-progress game, keyed by game id.

        ESPN is the primary source here, not API Ninjas: the score only
        drives the display and the halftime cutoff, and this call is made
        on a tight loop, so it was the largest consumer of the API Ninjas
        quota by far. The public ESPN scoreboard serves the same data for
        free. API Ninjas is folded in only for the games ESPN is missing.
        """
        scores = self.fetch_espn_scores(league)

        # API Ninjas fills in the games ESPN did not report, if any.
        try:
            for game in self.fetch_games(league):
                game_id = str(game.get("game_id"))
                if game_id in scores:
                    continue
                if game.get("status") not in ("in_progress", "live", "halftime"):
                    continue
                scores[game_id] = {
                    "home_score": game.get("home_score"),
                    "away_score": game.get("away_score"),
                    "period": game.get("period"),
                    "clock": game.get("clock"),
                    "status": game.get("status"),
                    "source": "api_ninjas",
                }
        except Exception as exc:  # noqa: BLE001
            logger.warning("listener: API Ninjas score fill-in failed: %s", exc)

        return scores

    def fetch_espn_scores(self, league: str = "nba") -> dict[str, dict[str, Any]]:
        """Live scores from the public ESPN scoreboard API."""
        try:
            resp = self.session.get(ESPN_SCOREBOARD_URL, timeout=self.timeout)
            resp.raise_for_status()
            payload = resp.json()
        except (requests.RequestException, ValueError) as exc:
            logger.warning("ESPN scoreboard fetch failed: %s", exc)
            return {}

        out: dict[str, dict[str, Any]] = {}
        for event in payload.get("events") or []:
            if not isinstance(event, dict):
                continue
            competition = (event.get("competitions") or [{}])[0]
            status = competition.get("status") or {}
            # ``status.period`` is a dict in some ESPN payloads and a plain
            # integer in others, so both shapes are accepted.
            period = status.get("period")
            period_number = (
                period.get("number") if isinstance(period, dict) else period
            )
            # The competitors live on the competition in the older payloads
            # and on the event in the newer ones.
            competitors = competition.get("competitors") or event.get("competitors") or []
            home = next((c for c in competitors if c.get("homeAway") == "home"), None)
            away = next((c for c in competitors if c.get("homeAway") == "away"), None)
            out[str(event.get("id") or competition.get("id"))] = {
                "home_score": (home or {}).get("score"),
                "away_score": (away or {}).get("score"),
                "period": period_number,
                "clock": (status.get("displayClock")),
                "status": (status.get("type") or {}).get("description"),
                "source": "espn",
            }
        return out

    # --- final results -----------------------------------------------------

    def fetch_final_results(
        self,
        league: str = "nba",
        target_date: Optional[date] = None,
    ) -> list[dict[str, Any]]:
        """The finished games of one slate, with their final scores.

        A game is *finished* when the feed reports a final status. The
        moneyline market resolves on that same signal, so this is what
        settles a trade.

        API Ninjas is the primary source because it takes an ET date and
        returns exactly that slate; ESPN is the fallback, and it is asked
        for the same date.
        """
        games = self.fetch_games(league, target_date=target_date)
        finals = [
            g
            for g in games
            if _is_final_status(g.get("status"), g.get("status_detail"))
        ]

        if not finals:
            espn = self.fetch_espn_finals(league, target_date)
            if espn:
                finals = espn

        logger.info(
            "API Ninjas returned %d finished %s game(s)%s",
            len(finals),
            league,
            f" for {target_date.isoformat()}" if target_date is not None else "",
        )
        return finals

    def fetch_espn_finals(
        self,
        league: str = "nba",
        target_date: Optional[date] = None,
    ) -> list[dict[str, Any]]:
        """Finished games from ESPN, in the same shape as the API Ninjas games.

        ESPN's scoreboard is keyed on the *local* date of the games it
        lists, so the date is only a hint: the results are filtered by the
        final status, and the caller matches them by team pair.
        """
        events = self._espn_events(league, target_date)
        return [g for g in events if g.get("finished")]

    def fetch_espn_schedule(
        self,
        league: str = "nba",
        target_date: Optional[date] = None,
    ) -> list[dict[str, Any]]:
        """Every game of a slate from ESPN, finished or not.

        This is the schedule fallback: when API Ninjas is unavailable (its
        monthly quota, for one) the day's games still have to be known, or
        no listener window is written and nothing is armed.
        """
        events = self._espn_events(league, target_date)
        # ``date`` is what the matcher and the daily batch read; ESPN's
        # event date is the local one, which is the ET slate date.
        for game in events:
            game["date"] = target_date.isoformat() if target_date else None
            game.pop("finished", None)
        return events

    def _espn_events(
        self,
        league: str = "nba",
        target_date: Optional[date] = None,
    ) -> list[dict[str, Any]]:
        """The ESPN scoreboard's events, normalised like API Ninjas games."""
        url = ESPN_SCOREBOARD_URL
        if target_date is not None:
            url = f"{url}?dates={target_date.strftime('%Y%m%d')}"

        try:
            resp = self.session.get(url, timeout=self.timeout)
            resp.raise_for_status()
            payload = resp.json()
        except (requests.RequestException, ValueError) as exc:
            logger.warning("ESPN scoreboard fetch failed: %s", exc)
            return []

        if not isinstance(payload, dict):
            logger.warning("ESPN scoreboard returned %s, expected an object", type(payload))
            return []

        out: list[dict[str, Any]] = []
        for event in payload.get("events") or []:
            if not isinstance(event, dict):
                continue
            competition = (event.get("competitions") or [{}])[0]
            status = competition.get("status") or {}
            status_type = status.get("type") or {}
            completed = bool(status_type.get("completed"))

            competitors = competition.get("competitors") or event.get("competitors") or []
            home = next((c for c in competitors if c.get("homeAway") == "home"), None)
            away = next((c for c in competitors if c.get("homeAway") == "away"), None)
            start = _iso_to_utc(competition.get("date") or event.get("date"))

            home_score = (home or {}).get("score")
            away_score = (away or {}).get("score")

            out.append(
                {
                    "game_id": str(event.get("id") or competition.get("id") or ""),
                    "league": league,
                    "status": "final" if completed else (status_type.get("state") or "scheduled"),
                    "status_detail": status_type.get("detail"),
                    "period": (status.get("period") or {}).get("number")
                    if isinstance(status.get("period"), dict)
                    else status.get("period"),
                    "clock": status.get("displayClock"),
                    "home_team": {
                        "name": ((home or {}).get("team") or {}).get("displayName", ""),
                        "abbreviation": str(
                            ((home or {}).get("team") or {}).get("abbreviation", "")
                        ).strip().lower(),
                        "team_id": "",
                    },
                    "away_team": {
                        "name": ((away or {}).get("team") or {}).get("displayName", ""),
                        "abbreviation": str(
                            ((away or {}).get("team") or {}).get("abbreviation", "")
                        ).strip().lower(),
                        "team_id": "",
                    },
                    "home_score": home_score,
                    "away_score": away_score,
                    "start_time": start.isoformat() if start else None,
                    "start_ts": int(start.timestamp()) if start else None,
                    "source": "espn",
                    # Kept for the finals filter, dropped by the schedule.
                    "finished": completed,
                }
            )
        return out

    # --- helpers -----------------------------------------------------------

    def games_for_date(self, target: date, league: str = "nba") -> list[dict[str, Any]]:
        """Games whose schedule date equals ``target``."""
        key = target.isoformat()
        return [g for g in self.fetch_games(league) if g.get("date") == key]

    def standings_for_team(self, abbr: str, league: str = "nba") -> Optional[dict[str, Any]]:
        """Standings row for one team abbreviation."""
        return self.fetch_standings(league).get(str(abbr or "").lower())
