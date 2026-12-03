"""Live score tracking for NBA games.

The sports WebSocket is the only push source for in-game state, but it is
the least reliable feed in the stack: it closes without a close frame, it
broadcasts every league, and it only emits frames for games in progress.

So it is treated as **optional**: it feeds the score display and the
halftime cutoff, and a REST fallback (API Ninjas, then ESPN) covers the
pre-game and finished states.

Nothing here gates a trade - the trigger rule never requires a score.
"""

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from config.settings import settings
from src.utils.market_parser import parse_float

logger = logging.getLogger(__name__)

# The length of an NBA quarter, in minutes. Overtime periods are not
# counted: the halftime cutoff is only ever about the first half.
QUARTER_MINUTES = 12

# How long a quarter break runs, in minutes.
BREAK_MINUTES = 2

# How much of a quarter is lost to stoppages - timeouts, free throws,
# reviews. A quarter's 12 minutes of clock time takes noticeably longer
# in real time, and this is what makes the tip-off clock a poor guide
# to the period once a game is a quarter or two in.
STOPPAGE_MINUTES = 4


def period_from_elapsed(minutes_since_tipoff: Optional[float]) -> Optional[int]:
    """The NBA period a game is in, derived from the time since tip-off.

    This is the last-resort fallback for when every score source is
    silent: the sports WebSocket often reports ``period=None`` and no
    clock, and the REST scoreboard is only consulted on a reconnect.
    Without *some* signal, the halftime cutoff cannot fire at all and
    the bot can trade well into the second half.

    It is an estimate, and a rough one: real games run longer than the
    sum of their quarters, because of stoppages and the halftime show.
    The boundaries below therefore allow for the stoppage time before
    the next period is assumed to start, which makes the estimate
    err towards the *earlier* period. That is the safe direction - a
    game that is really in Q3 is never reported as Q1, so the cutoff
    stops the trade rather than allowing a late one.
    """
    if minutes_since_tipoff is None:
        return None
    if minutes_since_tipoff < 0:
        return None

    # A quarter takes 12 minutes of clock time plus the stoppages, so a
    # period boundary falls at roughly 16, 32 and 48 minutes of elapsed
    # time. The boundary is the *start* of the next period.
    elapsed = float(minutes_since_tipoff)
    step = QUARTER_MINUTES + BREAK_MINUTES + STOPPAGE_MINUTES
    boundaries = [step, 2 * step, 3 * step]
    for index, boundary in enumerate(boundaries):
        if elapsed < boundary:
            return index + 1
    return 4



@dataclass
class LiveScore:
    """The live state of one game."""

    away_team: str = ""
    home_team: str = ""
    away_score: Optional[int] = None
    home_score: Optional[int] = None
    period: Optional[int] = None
    elapsed: Optional[str] = None
    clock: Optional[str] = None
    live: bool = False
    ended: bool = False
    status: str = ""
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "away_team": self.away_team,
            "home_team": self.home_team,
            "away_score": self.away_score,
            "home_score": self.home_score,
            "period": self.period,
            "elapsed": self.elapsed,
            "clock": self.clock,
            "live": self.live,
            "ended": self.ended,
            "status": self.status,
            "source": self.source,
        }


def _abbr(value: Any) -> str:
    return str(value or "").strip().lower()


def _int(value: Any) -> Optional[int]:
    parsed = parse_float(value)
    if parsed is None:
        return None
    try:
        return int(parsed)
    except (TypeError, ValueError):
        return None


class ScoreTracker:
    """Live scores keyed by the (away_abbr, home_abbr) pair.

    The sports feed's ``gameId`` is a different id space from Gamma's, so
    games are matched by team abbreviations.
    """

    def __init__(self) -> None:
        self._scores: dict[tuple[str, str], LiveScore] = {}
        # Games the listener is monitoring, keyed by the schedule game id, so
        # a REST score can be matched to the right (away, home) pair.
        self._game_ids: dict[str, tuple[str, str]] = {}
        # The tip-off time of each monitored game, keyed by the same
        # (away, home) pair. It lets the period be derived when the score
        # feeds report none.
        self._start_ts: dict[tuple[str, str], int] = {}

    def track_games(self, games: list[dict[str, Any]]) -> None:
        """Remember the monitored games so REST scores can be matched.

        The REST scoreboard is keyed by the schedule game id
        (``nba-20261117-nyk-tor``), while the tracker is keyed by the
        (away_abbr, home_abbr) pair.
        """
        self._game_ids = {}
        for game in games:
            game_id = str(game.get("game_id") or "").strip()
            away = _abbr(game.get("away_abbr"))
            home = _abbr(game.get("home_abbr"))
            if not game_id or not away or not home:
                continue
            self._game_ids[game_id] = (away, home)

            # Remember the tip-off time so the period can be derived from
            # the elapsed time when the feeds report no period.
            start_ts = game.get("start_ts")
            if start_ts is not None:
                try:
                    self._start_ts[(away, home)] = int(float(start_ts))
                except (TypeError, ValueError):
                    continue

    def key_for(self, away_abbr: str, home_abbr: str) -> tuple[str, str]:
        return (_abbr(away_abbr), _abbr(home_abbr))

    def get(self, away_abbr: str, home_abbr: str) -> Optional[LiveScore]:
        return self._scores.get(self.key_for(away_abbr, home_abbr))

    def period_for(self, away_abbr: str, home_abbr: str) -> Optional[int]:
        """The period a game is in, from a real source or from the clock.

        The sources are tried in order of reliability:

        1. the sports WebSocket frame,
        2. the REST scoreboard (API Ninjas, then ESPN),
        3. the tip-off clock, as a last resort.

        The clock is only a fallback because it is a rough estimate: it
        assumes a 12-minute quarter plus a fixed break, and it ignores
        the real stoppages (timeouts, free throws, reviews, the halftime
        show) that make a game run well past its nominal length. At 90
        minutes past tip-off it can be a whole period out.

        So it is deliberately biased: it reports the *earliest* period the
        elapsed time could be in, never a later one. A game that is
        actually in Q3 is never claimed to be in Q1, so the halftime
        cutoff errs towards stopping the trade, not towards allowing a
        late one.

        The derived value is returned only when the game is actually
        under way - before tip-off there is no period to speak of, and
        the trigger's own tip-off check handles that case.
        """
        score = self.get(away_abbr, home_abbr)
        if score is not None and score.period:
            return score.period

        start_ts = self._start_ts.get(self.key_for(away_abbr, home_abbr))
        if start_ts is None:
            return None
        elapsed = (time.time() - start_ts) / 60.0
        if elapsed < 0:
            return None
        return period_from_elapsed(elapsed)

    def apply_sports_frame(self, payload: dict[str, Any]) -> Optional[LiveScore]:
        """Apply one frame from the sports WebSocket.

        **Only NBA frames are accepted.** The feed broadcasts every league
        (cs2, dota2, tennis, ...), so the league filter is mandatory.
        """
        league = _abbr(payload.get("leagueAbbreviation"))
        if league != settings.sports_league:
            return None

        away = _abbr(payload.get("awayTeam"))
        home = _abbr(payload.get("homeTeam"))
        if not away or not home:
            return None

        score = self._scores.setdefault(
            (away, home), LiveScore(away_team=away, home_team=home)
        )
        score.away_score = _int(payload.get("awayScore"))
        score.home_score = _int(payload.get("homeScore"))
        score.period = _int(payload.get("period"))
        score.elapsed = payload.get("elapsed")
        score.clock = payload.get("clock")
        score.live = bool(payload.get("live"))
        score.ended = bool(payload.get("ended"))
        score.status = str(payload.get("status") or "")
        score.source = "sports_ws"

        logger.info(
            "Sports frame: %s @ %s %s-%s period=%s live=%s",
            away,
            home,
            score.away_score,
            score.home_score,
            score.period,
            score.live,
        )
        return score

    def apply_rest_scores(self, scores: dict[str, dict[str, Any]]) -> int:
        """Apply REST scores (API Ninjas / ESPN) for games with no live feed.

        Returns the number of games updated.
        """
        updated = 0
        for game_id, raw in scores.items():
            key = self._lookup_key(game_id)
            if key is None:
                continue
            score = self._scores.setdefault(key, LiveScore())
            score.away_score = _int(raw.get("away_score"))
            score.home_score = _int(raw.get("home_score"))
            score.period = _int(raw.get("period"))
            score.clock = raw.get("clock")
            score.status = str(raw.get("status") or "")
            score.source = str(raw.get("source") or "rest")
            updated += 1
        return updated

    def _lookup_key(self, game_id: str) -> Optional[tuple[str, str]]:
        """Find the tracked key for a schedule game id.

        API Ninjas game ids look like ``nba-20261117-nyk-tor`` - the away and
        home abbreviations are the last two dash-separated parts.
        """
        tracked = self._game_ids.get(str(game_id or ""))
        if tracked is not None:
            return tracked
        parts = str(game_id or "").split("-")
        if len(parts) < 2:
            return None
        away, home = _abbr(parts[-2]), _abbr(parts[-1])
        if not away or not home:
            return None
        key = (away, home)
        return key if key in self._scores else None

    def all_scores(self) -> list[dict[str, Any]]:
        return [score.to_dict() for score in self._scores.values()]
