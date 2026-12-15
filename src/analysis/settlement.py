"""Settle a triggered trade against the game's final result.

The bot buys a team's moneyline token when the price falls far enough.
What that trade is *worth* is only known once the game is over: a winning
team's token pays 1.00 a share, a losing team's token pays 0.00.

This module answers three questions:

* did the monitored team win?
* what did the position settle at?
* what was the profit or loss?

The settlement price is the **recovery sell price** when it was reached,
and the resolution value (1.00 for a win, 0.00 for a loss) when it was not.
A recovery sell at the pre-game price that never filled is not a realised
profit - the position only ever settles at its resolution value, so the
unfilled recovery sell is reported as "still resting", not as profit.

Pure functions only - no I/O - so the rules are unit testable.
"""

import logging
from typing import Any, Optional

from src.utils.market_parser import parse_float

logger = logging.getLogger(__name__)

# The payout of a winning conditional token, and of a losing one.
WIN_PAYOUT = 1.0
LOSS_PAYOUT = 0.0

# The settlement states a trade can be in.
WIN = "win"
LOSS = "loss"
PENDING = "pending"


def _abbr(value: Any) -> str:
    return str(value or "").strip().lower()


def _int(value: Any) -> Optional[int]:
    """Coerce a score to an int, or None when it is missing."""
    parsed = parse_float(value)
    if parsed is None:
        return None
    try:
        return int(parsed)
    except (TypeError, ValueError):
        return None


def team_abbreviation(team: Any, game: Optional[dict[str, Any]] = None) -> str:
    """The abbreviation of a team, from a name or a team object.

    The traded team is stored by *name* ("76ers"), while the score feeds
    use the abbreviation ("phi"). Matching the two is what decides who
    won, so the name is mapped to its abbreviation through the game's own
    team list.
    """
    if isinstance(team, dict):
        found = _abbr(team.get("abbreviation"))
        if found:
            return found
        team = team.get("name")

    text = str(team or "").strip()
    if not text:
        return ""

    lowered = text.lower()
    if game:
        for role in ("away", "home"):
            entry = (game.get("team_tokens") or {}).get(role) or {}
            abbr = _abbr(entry.get("abbreviation"))
            name = str(entry.get("name") or "").strip().lower()
            if not abbr:
                continue
            if lowered == abbr or lowered == name:
                return abbr
        for key in ("away_abbr", "home_abbr"):
            abbr = _abbr(game.get(key))
            if abbr and lowered == abbr:
                return abbr
        # The game's own team names, for a game that carries no token map.
        for role, abbr_key, name_key in (
            ("away", "away_abbr", "away_team"),
            ("home", "home_abbr", "home_team"),
        ):
            abbr = _abbr(game.get(abbr_key))
            name = str(game.get(name_key) or "").strip().lower()
            if abbr and lowered in (abbr, name):
                return abbr

    return lowered


# The same team is spelled differently by each source: the Polymarket slug
# and the bot's own records use one abbreviation ("gsw", "nyk", "nop"), the
# ESPN scoreboard another ("GS", "NY", "NO"). Matching on the raw string
# therefore misses games, and a missed game shows no result even though it
# is over. Each alias is mapped to one canonical abbreviation, and both
# sides of a comparison go through it.
_TEAM_ALIASES = {
    "gs": "gsw", "gsw": "gsw", "golden state": "gsw",
    "ny": "nyk", "nyk": "nyk", "new york": "nyk",
    "no": "nop", "nop": "nop", "new orleans": "nop",
    "utah": "uta", "uta": "uta",
    "wsh": "was", "was": "was", "washington": "was",
    "bkn": "bkn", "brooklyn": "bkn",
    "phx": "phx", "phoenix": "phx",
    "sa": "sas", "sas": "sas", "san antonio": "sas",
    "cha": "cha", "charlotte": "cha",
    "cle": "cle", "cleveland": "cle",
    "den": "den", "denver": "den",
    "por": "por", "portland": "por",
    "det": "det", "detroit": "det",
    "phi": "phi", "philadelphia": "phi",
    "orl": "orl", "orlando": "orl",
    "chi": "chi", "chicago": "chi",
    "mia": "mia", "miami": "mia",
    "mil": "mil", "milwaukee": "mil",
    "dal": "dal", "dallas": "dal",
    "mem": "mem", "memphis": "mem",
    "hou": "hou", "houston": "hou",
    "atl": "atl", "atlanta": "atl",
    "min": "min", "minnesota": "min",
    "lal": "lal", "los angeles lakers": "lal",
    "lac": "lac", "la clippers": "lac",
    "tor": "tor", "toronto": "tor",
    "bos": "bos", "boston": "bos",
    "sac": "sac", "sacramento": "sac",
    "okc": "okc", "oklahoma city": "okc",
    "ind": "ind", "indiana": "ind",
}


def canonical_team(abbr: Any) -> str:
    """One abbreviation per team, whatever source spelled it."""
    key = _abbr(abbr)
    return _TEAM_ALIASES.get(key, key)


def team_role(game: dict[str, Any], abbr: str) -> Optional[str]:
    """The side ("away" or "home") a team abbreviation plays on.

    The final scores are ordered away-then-home, so the abbreviation has to
    be resolved to a side before it can be compared with the winner.
    """
    target = canonical_team(abbr)
    if not target:
        return None

    for role in ("away", "home"):
        entry = (game.get("team_tokens") or {}).get(role) or {}
        if canonical_team(entry.get("abbreviation")) == target:
            return role

    for role, key in (("away", "away_abbr"), ("home", "home_abbr")):
        if canonical_team(game.get(key)) == target:
            return role

    return None


# Kept as the internal name the settlement code already used.
_team_role = team_role

def match_result(
    game: dict[str, Any],
    results: list[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """The final result of the game's matchup, or None when it is unknown.

    The match is on the **away/home abbreviation pair**, which is the only
    key both sources agree on. The date is *not* part of the match: the
    scoreboard's date and the Polymarket slug's date can differ by a day
    around midnight, and the pair is unique within a slate anyway.

    The abbreviations are canonicalised first: ESPN says "GS", "NY", "NO",
    "UTAH" where Polymarket says "gsw", "nyk", "nop", "uta", so comparing
    the raw strings would silently miss those games.
    """
    away = canonical_team(game.get("away_abbr"))
    home = canonical_team(game.get("home_abbr"))
    if not away or not home:
        return None

    for result in results:
        result_away = canonical_team((result.get("away_team") or {}).get("abbreviation"))
        result_home = canonical_team((result.get("home_team") or {}).get("abbreviation"))
        if result_away == away and result_home == home:
            return result
    return None


def settle_trade(
    trade: dict[str, Any],
    game: dict[str, Any],
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    """Settle one trade against the game's final result.

    Returns a dict with:

    ``settled``   whether the game is over and the outcome is known
    ``outcome``   ``"win"``, ``"loss"`` or ``"pending"``
    ``won``       whether the monitored team won (None while pending)
    ``payout``    what the position settled at, per share
    ``pnl``       the profit or loss on the position, in quote currency
    ``sell_filled`` whether the recovery sell filled before resolution

    The recovery sell is only counted when it actually filled. It is a
    resting GTC order at the pre-game price: if the market never traded
    back up to it, the position settles at the resolution value instead,
    and reporting the recovery price as the profit would overstate it.
    """
    buy_price = parse_float(trade.get("buy_price"))
    size = parse_float(trade.get("filled_size")) or parse_float(trade.get("size")) or 0.0
    sell_price = parse_float(trade.get("sell_price"))

    outcome = {
        "settled": False,
        "outcome": PENDING,
        "won": None,
        "payout": None,
        "pnl": None,
        "sell_filled": False,
        "final_score": None,
        "winner": None,
    }

    if buy_price is None or not size:
        # Nothing was bought, so there is nothing to settle.
        return outcome

    result = match_result(game, results)
    if result is None:
        return outcome

    away_score = _int(result.get("away_score"))
    home_score = _int(result.get("home_score"))
    if away_score is None or home_score is None:
        return outcome

    monitored = team_abbreviation(trade.get("team"), game)
    if not monitored:
        return outcome

    outcome["final_score"] = f"{away_score}-{home_score}"
    if away_score == home_score:
        # A tie cannot settle a moneyline. Leave it pending rather than
        # guessing a winner.
        return outcome

    # The winner is a *role* ("away" or "home"), and the monitored team is
    # an abbreviation, so the monitored team's role is resolved first.
    winner = "away" if away_score > home_score else "home"
    monitored_role = _team_role(game, monitored)
    if monitored_role is None:
        return outcome

    won = monitored_role == winner
    outcome["won"] = won
    outcome["winner"] = winner
    outcome["settled"] = True
    outcome["outcome"] = WIN if won else LOSS

    payout = WIN_PAYOUT if won else LOSS_PAYOUT
    outcome["payout"] = payout

    # The recovery sell only realises a profit if it filled. ``sell_price``
    # alone is not proof: the order is recorded whether or not it traded.
    # The fill flag lives on the game (the listener records it when the
    # user socket reports the fill), so it is read from either place.
    sell_filled = bool(trade.get("sell_filled")) or bool(game.get("sell_filled"))
    if sell_filled and sell_price is not None:
        outcome["sell_filled"] = True
        outcome["payout"] = float(sell_price)

    outcome["pnl"] = round((outcome["payout"] - float(buy_price)) * float(size), 4)
    return outcome
