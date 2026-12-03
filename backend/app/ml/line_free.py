"""Feature list that is not allowed to see a betting line.

The owner ruled on 2026-12-03 that the line is not a training input.
This module is the only list. The trainer imports it. It does not rebuild
the list inline. A later study can import the same list.

The list is box-score form plus injury columns. It is not the headline
list: the headline list includes opening game odds, and those are denied
here. Prop lines and prop prices are denied even though they can sit on
the export.
"""

from __future__ import annotations

from collections.abc import Sequence

from app.ml.absence import ABSENCE_FEATURE_COLUMNS, OFFICIAL_COUNT_COLUMNS
from app.ml.ablation_injury import PLAYER_P_OUT
from app.ml.baseline import LINE_COLUMNS
from app.ml.features import COUNT_COLUMNS, form_column_names
from app.ml.game_odds import ODDS_COLUMNS
from app.ml.prop_lines import prop_line_column_names, prop_price_column_names

# Prefixes that are line or odds columns even if a new name is added later.
_DENY_PREFIXES: tuple[str, ...] = (
    "prop_line_",
    "prop_over_odds_",
    "prop_under_odds_",
    "prop_milestone_odds_",
    "opening_",
    "team_implied_",
    "opp_implied_",
)

# Words that mean the column was built from a price or a line.
_DENY_WORDS: tuple[str, ...] = (
    "vig",
    "line_movement",
    "missing_line",
    "implied_prob",
)


class LineFreeError(ValueError):
    """A feature list would let the model see a line or a price."""


def line_free_feature_names() -> tuple[str, ...]:
    """Return the only columns the edge model may fit.

    Box-score schedule and form, teammate absence, official injury counts,
    and ``player_injury_p_out``. Game odds are not included. Prop lines are
    not included. The raw status word is not included; ``player_injury_p_out``
    is the mapped number.
    """
    return (
        ("is_home",)
        + COUNT_COLUMNS
        + form_column_names()
        + ABSENCE_FEATURE_COLUMNS
        + OFFICIAL_COUNT_COLUMNS
        + (PLAYER_P_OUT,)
    )


def denied_line_feature_names() -> tuple[str, ...]:
    """Return names that are never features.

    The tuple is the known columns. :func:`is_denied_feature` also rejects
    a new name that starts with a line or odds prefix.
    """
    return ODDS_COLUMNS + LINE_COLUMNS + prop_line_column_names() + prop_price_column_names()


def is_denied_feature(name: str) -> bool:
    """Return whether ``name`` is a line, a price, or a game-odds column."""
    if name in set(denied_line_feature_names()):
        return True
    if name.startswith("y_"):
        return True
    if name.startswith(_DENY_PREFIXES):
        return True
    lowered = name.lower()
    return any(word in lowered for word in _DENY_WORDS)


def assert_line_free_features(names: Sequence[str]) -> None:
    """Raise unless every name is on the line-free list and none are denied.

    The allow-list is checked against the deny rule first, so a bad edit to
    :func:`line_free_feature_names` fails here even when ``names`` is that list.

    Raises:
        LineFreeError: a name is denied, or a name is not on the allow-list.
    """
    allowed = line_free_feature_names()
    dirty = [name for name in allowed if is_denied_feature(name)]
    if dirty:
        raise LineFreeError(
            "line-free feature list includes a line or odds column: " + ", ".join(dirty)
        )
    allowed_set = set(allowed)
    blocked = [name for name in names if is_denied_feature(name) or name not in allowed_set]
    if blocked:
        raise LineFreeError(
            "feature matrix includes a column that is not line-free: " + ", ".join(blocked)
        )
