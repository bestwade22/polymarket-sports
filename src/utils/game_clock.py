"""Format the live game state as a human-readable label.

The score feeds report the state of a game as two separate values:

* ``period`` - the NBA period number (1 = Q1, 2 = Q2, 3 = Q3, 4 = Q4)
* ``clock`` - the time left in the period, as ``M:SS`` (e.g. ``"6:10"``)

Together they answer "when in the game was this?", which is what a reader
actually wants to know about a trade: a trigger at ``Q2 6:10`` is a very
different event from one at ``Q4 0:03``.

The two feeds spell the clock differently, so the parser accepts the
shapes that actually appear:

* ``"6:10"``    - minutes and seconds
* ``"6.10"``    - some feeds use a dot
* ``"6"``       - minutes only
* ``""`` / None - no clock available
"""

from typing import Any, Optional

# The quarter label for each NBA period. Period 1 is the first quarter.
_QUARTER_LABELS = {
    1: "Q1",
    2: "Q2",
    3: "Q3",
    4: "Q4",
    5: "OT",
    6: "OT2",
}


def parse_clock(clock: Any) -> Optional[str]:
    """Normalise a feed clock value to ``M:SS``.

    Returns None when the clock is missing or cannot be parsed. The seconds
    are zero-padded so ``"6:1"`` becomes ``"6:01"``.
    """
    if clock is None:
        return None
    raw = str(clock).strip()
    if not raw:
        return None

    # Some feeds append a unit or a trailing marker ("6:10", "6:10 PM").
    raw = raw.split()[0]
    # A dot is used as the minutes/seconds separator by some feeds.
    raw = raw.replace(".", ":")
    parts = raw.split(":")
    if not parts or len(parts) > 3:
        return None

    try:
        numbers = [int(part) for part in parts]
    except ValueError:
        return None

    if len(numbers) == 1:
        minutes, seconds = numbers[0], 0
    elif len(numbers) == 2:
        minutes, seconds = numbers[0], numbers[1]
    else:
        minutes, seconds = numbers[0], numbers[1]

    if minutes < 0 or seconds < 0:
        return None
    return f"{minutes}:{seconds:02d}"


def period_label(period: Any) -> Optional[str]:
    """The quarter label for a period number, e.g. 2 -> "Q2"."""
    if period is None:
        return None
    try:
        number = int(period)
    except (TypeError, ValueError):
        return None
    return _QUARTER_LABELS.get(number)


def game_clock_label(period: Any, clock: Any) -> Optional[str]:
    """A label for the game state, e.g. ``"Q2 6:10"``.

    Returns None when neither the period nor the clock is known, so the
    caller can tell "no data" apart from "data that happens to be empty".

    The period is shown on its own when the clock is missing ("Q2"), and
    the clock on its own when the period is missing ("6:10").
    """
    label = period_label(period)
    parsed = parse_clock(clock)

    if label and parsed:
        return f"{label} {parsed}"
    if label:
        return label
    return parsed


def game_clock_text(period: Any, clock: Any) -> str:
    """The game clock label, or "-" when nothing is known.

    The dash matches the dashboard's convention for an empty cell.
    """
    return game_clock_label(period, clock) or "-"
