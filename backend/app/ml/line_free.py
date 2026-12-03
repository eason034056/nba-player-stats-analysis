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

import re
from collections.abc import Sequence

from app.ml.absence import ABSENCE_FEATURE_COLUMNS, OFFICIAL_COUNT_COLUMNS
from app.ml.ablation_injury import PLAYER_P_OUT
from app.ml.baseline import LINE_COLUMNS, POST_TIP_COLUMNS
from app.ml.features import COUNT_COLUMNS, form_column_names
from app.ml.game_odds import ODDS_COLUMNS
from app.ml.prop_lines import prop_line_column_names, prop_price_column_names

# A new column that starts with one of these is a line, a price, or a label.
_DENY_PREFIXES: tuple[str, ...] = (
    "closing_",
    "opening_",
    "line_",
    "prop_",
    "implied_",
    "y_",
    "vig_",
    "team_implied_",
    "opp_implied_",
)

# Matched as the whole name or as one piece split on "_".
# "vigorous" and "lineup" are not these words, so they stay allowed.
_DENY_TOKENS: frozenset[str] = frozenset(
    {
        "vig",
        "line",
        "spread",
        "total",
        "price",
        "book",
        "consensus",
    }
)

# Exact names from the sibling multi-season block list that a prefix misses.
_DENY_EXACT: frozenset[str] = frozenset(
    {
        "game_odds_snapshots",
        "player_prop_snapshots",
        "missing_line",
        "line_missing",
        "implied_prob",
        "implied_probability",
        "no_vig_prob",
        "line_movement",
    }
)

_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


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


def _folded_name(name: str) -> str:
    """Return ``name`` in lower snake case, so ``Opening_spread`` and ``openingSpread`` match."""
    return _CAMEL_BOUNDARY.sub("_", name).lower()


def is_denied_feature(name: str) -> bool:
    """Return whether ``name`` is a line, a price, a label, or a game-odds column.

    The check ignores letter case. ``closing_``, ``opening_``, ``line_``,
    ``prop_``, and ``implied_`` are denied as prefixes. ``closing`` also
    matches when no underscore follows it, so ``Closingline`` and
    ``CLOSINGLINE`` are denied. A name that contains ``odds`` or
    ``moneyline``, or that ends in ``_odds``, is denied. Short words
    (``vig``, ``line``, ``spread``, ``total``, ``price``, ``book``,
    ``consensus``) match the whole name or one ``_`` piece. The piece
    ``books`` counts as ``book``. ``vigorous`` is not denied. This is the
    list a later study should import.
    """
    folded = _folded_name(name)
    known = {_folded_name(item) for item in denied_line_feature_names()}
    known.update(_folded_name(item) for item in POST_TIP_COLUMNS)
    known.update(_DENY_EXACT)
    if folded in known:
        return True
    if folded.startswith(_DENY_PREFIXES):
        return True
    # The camel split needs a lower-to-upper boundary, which ``Closingline``
    # and ``CLOSINGLINE`` do not have. The prefix is still ``closing``.
    if "closing_" in _DENY_PREFIXES and folded.startswith("closing"):
        return True
    if "odds" in folded or "moneyline" in folded or folded.endswith("_odds"):
        return True
    return any(_deny_token(token) in _DENY_TOKENS for token in folded.split("_"))


def _deny_token(token: str) -> str:
    """Return the deny word for one ``_`` piece. ``books`` is ``book``."""
    if token == "books":
        return "book"
    return token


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
