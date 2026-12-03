"""Opt-in prop line for one player-game market.

``build_dataset`` calls this only when ``--include-prop-lines`` is set.
The default export does not call it, and the default column list does not
change. The placeholder-opener flag is not an argument here. A prop row
stamped after T, including a stamp at tip, is not a feature.

``asof.py`` builds T and does not compare timestamps. Game odds use
``row_is_visible``, which is ``snapshot_at <= T``. This feature uses that
same comparison through ``line_visible_at_t``. Exactly T is in.
``--exclude-props-at-T`` is a second switch, default off. On drops the
equal instant and keeps only ``snapshot_at < T``.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from app.ml.baseline import KIND_RANK, BaselineError, line_visible_at_t
from app.ml.game_odds import median_value
from app.ml.labels import CATALOG_MARKETS

UTC = timezone.utc
PROP_LINE_SOURCE = "player_prop_snapshots"

# T is applied in Python. SQL does not compare snapshot_at with tip, so a
# non-default --hours-before-tip cannot drift from the rest of the row.
PROP_SNAPSHOT_SQL = """
SELECT p.league, p.bdl_game_id, p.bdl_player_id, p.book_key, p.market,
       p.snapshot_kind, p.snapshot_at, p.line
FROM player_prop_snapshots p
JOIN games g ON g.league = p.league AND g.bdl_game_id = p.bdl_game_id
WHERE p.league = $1
  AND g.season = $2
  AND p.snapshot_at IS NOT NULL
ORDER BY p.bdl_game_id, p.bdl_player_id, p.market, p.book_key, p.snapshot_at
"""

# Same rows as PROP_SNAPSHOT_SQL, plus the posted prices. Used only when
# --include-prop-prices is on. T is still applied in Python.
PROP_SNAPSHOT_PRICE_SQL = """
SELECT p.league, p.bdl_game_id, p.bdl_player_id, p.book_key, p.market,
       p.snapshot_kind, p.snapshot_at, p.line,
       p.over_odds, p.under_odds, p.milestone_odds
FROM player_prop_snapshots p
JOIN games g ON g.league = p.league AND g.bdl_game_id = p.bdl_game_id
WHERE p.league = $1
  AND g.season = $2
  AND p.snapshot_at IS NOT NULL
ORDER BY p.bdl_game_id, p.bdl_player_id, p.market, p.book_key, p.snapshot_at
"""


class PropLineError(ValueError):
    """A prop line cannot be used as a feature."""


@dataclass(frozen=True, slots=True)
class PropSnapshot:
    """One ``player_prop_snapshots`` row. The line is not a label.

    ``snapshot_at`` may be missing. A missing timestamp is not a feature.
    This record does not carry the placeholder flag.
    """

    league: str
    bdl_game_id: int
    bdl_player_id: int
    book_key: str
    market: str
    snapshot_kind: str
    snapshot_at: datetime | None
    line: float
    over_odds: int | None = None
    under_odds: int | None = None
    milestone_odds: int | None = None


def prop_line_column(market: str) -> str:
    """Return the feature column for one catalog market's own line."""
    if market not in CATALOG_MARKETS:
        raise PropLineError(f"{market} is not a catalog market")
    return f"prop_line_{market}"


def prop_line_column_names() -> tuple[str, ...]:
    """Feature columns added when ``--include-prop-lines`` is on, in catalog order."""
    return tuple(prop_line_column(market) for market in CATALOG_MARKETS)


def prop_over_odds_column(market: str) -> str:
    """American over price for one catalog market. Not a model feature."""
    if market not in CATALOG_MARKETS:
        raise PropLineError(f"{market} is not a catalog market")
    return f"prop_over_odds_{market}"


def prop_under_odds_column(market: str) -> str:
    """American under price for one catalog market. Not a model feature."""
    if market not in CATALOG_MARKETS:
        raise PropLineError(f"{market} is not a catalog market")
    return f"prop_under_odds_{market}"


def prop_book_quotes_column(market: str) -> str:
    """JSON quotes for one market. The study reads this. It is not a feature."""
    if market not in CATALOG_MARKETS:
        raise PropLineError(f"{market} is not a catalog market")
    return f"prop_book_quotes_{market}"


def prop_book_quotes_column_names() -> tuple[str, ...]:
    """One JSON column per catalog market, in catalog order."""
    return tuple(prop_book_quotes_column(market) for market in CATALOG_MARKETS)


def prop_price_column_names() -> tuple[str, ...]:
    """Price columns added when ``--include-prop-prices`` is on.

    Over then under, in catalog order, after the line columns. These are
    for scoring a bet. They are not features.
    """
    names: list[str] = []
    for market in CATALOG_MARKETS:
        names.append(prop_over_odds_column(market))
        names.append(prop_under_odds_column(market))
    return tuple(names)


def assert_prop_lines_opt_in(include_prop_lines: bool) -> None:
    """Raise when a caller would read prop snapshots with the flag off.

    ``require_feature_source("player_prop_snapshots")`` still rejects the
    table. This function is the only opt-in, and it does not register the
    table on the default allow-list.
    """
    if not include_prop_lines:
        raise PropLineError(
            "player_prop_snapshots is not read unless include_prop_lines is true. "
            "The default dataset does not use prop lines as features."
        )


def snapshot_visible_at_t(
    snapshot_at: datetime | None,
    as_of: datetime | None,
    *,
    exclude_exact_t: bool = False,
) -> bool:
    """Return whether one prop snapshot may be a feature at T.

    The comparison is ``line_visible_at_t``: ``snapshot_at <= T``. That is
    the same rule ``row_is_visible`` uses for game odds. Exactly T is in.
    One microsecond after T is out. A missing timestamp is out.

    ``exclude_exact_t`` drops a snapshot whose UTC instant equals T and
    keeps an earlier one. It does not admit a later snapshot.

    The placeholder-opener flag is not an argument. This function cannot
    admit a tip-stamped row.

    Raises:
        PropLineError: a present timestamp has no timezone.
    """
    if snapshot_at is None or as_of is None:
        return False
    try:
        visible = line_visible_at_t(snapshot_at, as_of)
    except BaselineError as exc:
        raise PropLineError(str(exc)) from exc
    if not visible:
        return False
    if exclude_exact_t and snapshot_at.astimezone(UTC) == as_of.astimezone(UTC):
        return False
    return True


def _rank(row: PropSnapshot) -> tuple[datetime, int, float]:
    if row.snapshot_at is None:
        raise PropLineError("a visible prop line has no timestamp")
    if row.snapshot_kind not in KIND_RANK:
        raise PropLineError(f"unknown snapshot_kind {row.snapshot_kind!r}")
    return (row.snapshot_at, KIND_RANK[row.snapshot_kind], row.line)


def _best_visible_books(
    rows: Sequence[PropSnapshot],
    *,
    league: str,
    bdl_game_id: int,
    bdl_player_id: int,
    market: str,
    as_of: datetime,
    exclude_exact_t: bool = False,
) -> dict[str, PropSnapshot]:
    """Keep the latest visible snapshot per book for one market.

    The line and the prices both use this set, so a price cannot come from
    a book that did not supply the line, and a snapshot after T is out of
    both.
    """
    best: dict[str, PropSnapshot] = {}
    for row in rows:
        if row.league != league or row.bdl_game_id != bdl_game_id or row.bdl_player_id != bdl_player_id:
            continue
        if row.market != market:
            continue
        if row.snapshot_kind not in KIND_RANK:
            raise PropLineError(f"unknown snapshot_kind {row.snapshot_kind!r}")
        if not snapshot_visible_at_t(row.snapshot_at, as_of, exclude_exact_t=exclude_exact_t):
            continue
        current = best.get(row.book_key)
        if current is None or _rank(row) > _rank(current):
            best[row.book_key] = row
    return best


def median_prop_line_at_t(
    rows: Sequence[PropSnapshot],
    *,
    league: str,
    bdl_game_id: int,
    bdl_player_id: int,
    market: str,
    as_of: datetime,
    exclude_exact_t: bool = False,
) -> float | None:
    """Return the median of the latest visible line per book for one market.

    A row counts only when its market is ``market`` and
    :func:`snapshot_visible_at_t` is true. Each book keeps one row:
    the latest timestamp, then closing over live over opening on a tie.
    No eligible book returns None, not zero. ``exclude_exact_t`` drops
    snapshots stamped exactly at T.

    Args:
        rows: Snapshots for any game. Other games, players, and markets
            are ignored.
        league: League of the player-game.
        bdl_game_id: Game of the player-game.
        bdl_player_id: Player of the player-game.
        market: The row's own catalog market. Other markets are not read.
        as_of: T for this player-game.
        exclude_exact_t: Drop snapshots whose instant equals T.

    Raises:
        PropLineError: a timestamp has no timezone, or a kind is not
            opening, live, or closing.
    """
    best = _best_visible_books(
        rows,
        league=league,
        bdl_game_id=bdl_game_id,
        bdl_player_id=bdl_player_id,
        market=market,
        as_of=as_of,
        exclude_exact_t=exclude_exact_t,
    )
    return median_value([row.line for row in best.values()])


def median_prop_prices_at_t(
    rows: Sequence[PropSnapshot],
    *,
    league: str,
    bdl_game_id: int,
    bdl_player_id: int,
    market: str,
    as_of: datetime,
    exclude_exact_t: bool = False,
) -> tuple[float | None, float | None]:
    """Return the median over price and under price for the books that set the line.

    Visibility is ``snapshot_at <= T``, the same rule as the line. A book
    with a line and a null price is skipped for that side only. No price
    returns None, not -110.

    Returns:
        ``(over_odds, under_odds)``. Milestone-only markets leave both None
        when those columns are null.
    """
    best = _best_visible_books(
        rows,
        league=league,
        bdl_game_id=bdl_game_id,
        bdl_player_id=bdl_player_id,
        market=market,
        as_of=as_of,
        exclude_exact_t=exclude_exact_t,
    )
    overs = [float(row.over_odds) for row in best.values() if row.over_odds is not None]
    unders = [float(row.under_odds) for row in best.values() if row.under_odds is not None]
    return median_value(overs), median_value(unders)


# A posted American price sits at or outside 100. The gap in between is not a price.
_MIN_AMERICAN = 100.0
# Lines are halves and integers. This only absorbs binary float noise.
_LINE_MATCH = 1e-6


def _implied_probability(price: object) -> float | None:
    """American odds as an implied probability. An unusable price is None."""
    if isinstance(price, bool) or price is None:
        return None
    try:
        american = float(price)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(american) or abs(american) < _MIN_AMERICAN:
        return None
    if american < 0:
        return abs(american) / (abs(american) + 100.0)
    return 100.0 / (american + 100.0)


def _american_from_implied(probability: float) -> float:
    """Implied probability back to American odds. 0.5 is +100."""
    if not math.isfinite(probability) or probability <= 0.0 or probability >= 1.0:
        raise PropLineError("implied probability must be strictly between 0 and 1")
    if probability > 0.5:
        return -100.0 * probability / (1.0 - probability)
    return 100.0 * (1.0 - probability) / probability


def prices_at_posted_line(
    books: Sequence[Mapping[str, object]],
    bet_line: float,
) -> tuple[float | None, float | None, bool]:
    """Price one bet from the books that posted ``bet_line``.

    Each matching book's American price is converted to an implied
    probability. The median of those probabilities is converted back to
    American odds. A median of the raw American numbers is not used,
    because a negative price and a positive price do not average.

    ``books`` items use the keys ``line``, ``over``, and ``under``.
    A book on a different line is ignored. No matching book returns
    ``(None, None, False)`` so the caller can skip the pick. A matching
    book with a missing side leaves that side None and still counts as
    posted.

    Args:
        books: One quote per book. Other lines stay in the list.
        bet_line: The line being bet. It is not a training input.

    Returns:
        ``(over_american, under_american, posted)``.
    """
    if not math.isfinite(bet_line):
        return None, None, False
    matched: list[Mapping[str, object]] = []
    for book in books:
        raw_line = book.get("line")
        if isinstance(raw_line, bool) or raw_line is None:
            continue
        try:
            line = float(raw_line)
        except (TypeError, ValueError):
            continue
        if math.isfinite(line) and abs(line - bet_line) <= _LINE_MATCH:
            matched.append(book)
    if not matched:
        return None, None, False
    over_probs = [prob for book in matched if (prob := _implied_probability(book.get("over"))) is not None]
    under_probs = [prob for book in matched if (prob := _implied_probability(book.get("under"))) is not None]
    over_median = median_value(over_probs)
    under_median = median_value(under_probs)
    over = None if over_median is None else _american_from_implied(over_median)
    under = None if under_median is None else _american_from_implied(under_median)
    return over, under, True


def book_quotes_at_t(
    rows: Sequence[PropSnapshot],
    *,
    league: str,
    bdl_game_id: int,
    bdl_player_id: int,
    market: str,
    as_of: datetime,
    exclude_exact_t: bool = False,
) -> str:
    """JSON quotes for the books visible at T. Not a model feature.

    Each book keeps its own line and its own prices. The study uses
    :func:`prices_at_posted_line` on this list. :func:`median_prop_prices_at_t`
    is unchanged and still returns a median of raw American odds.
    """
    best = _best_visible_books(
        rows,
        league=league,
        bdl_game_id=bdl_game_id,
        bdl_player_id=bdl_player_id,
        market=market,
        as_of=as_of,
        exclude_exact_t=exclude_exact_t,
    )
    payload = [
        {
            "book": row.book_key,
            "line": float(row.line),
            "over": None if row.over_odds is None else float(row.over_odds),
            "under": None if row.under_odds is None else float(row.under_odds),
        }
        for row in best.values()
    ]
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def prop_line_feature_values(
    rows: Sequence[PropSnapshot],
    *,
    league: str,
    bdl_game_id: int,
    bdl_player_id: int,
    as_of: datetime,
    exclude_exact_t: bool = False,
) -> dict[str, float | None]:
    """Return one prop-line column per catalog market for this player-game.

    Each column uses only that market's snapshots. A market with no line
    at or before T is None. ``exclude_exact_t`` also drops the equal instant.
    """
    values: dict[str, float | None] = {}
    for market in CATALOG_MARKETS:
        values[prop_line_column(market)] = median_prop_line_at_t(
            rows,
            league=league,
            bdl_game_id=bdl_game_id,
            bdl_player_id=bdl_player_id,
            market=market,
            as_of=as_of,
            exclude_exact_t=exclude_exact_t,
        )
    return values


def prop_price_feature_values(
    rows: Sequence[PropSnapshot],
    *,
    league: str,
    bdl_game_id: int,
    bdl_player_id: int,
    as_of: datetime,
    exclude_exact_t: bool = False,
) -> dict[str, float | None]:
    """Return over and under American prices for every catalog market.

    The clock is the same ``snapshot_at <= T`` rule as the line. A market
    with no posted side is None.
    """
    values: dict[str, float | None] = {}
    for market in CATALOG_MARKETS:
        over, under = median_prop_prices_at_t(
            rows,
            league=league,
            bdl_game_id=bdl_game_id,
            bdl_player_id=bdl_player_id,
            market=market,
            as_of=as_of,
            exclude_exact_t=exclude_exact_t,
        )
        values[prop_over_odds_column(market)] = over
        values[prop_under_odds_column(market)] = under
    return values


def prop_book_quote_values(
    rows: Sequence[PropSnapshot],
    *,
    league: str,
    bdl_game_id: int,
    bdl_player_id: int,
    as_of: datetime,
    exclude_exact_t: bool = False,
) -> dict[str, str]:
    """One JSON quote list per catalog market, for the edge study only.

    The median price columns stay what :func:`median_prop_prices_at_t`
    writes. These columns keep each book's line so a later score can
    drop a book that posted a different number.
    """
    values: dict[str, str] = {}
    for market in CATALOG_MARKETS:
        values[prop_book_quotes_column(market)] = book_quotes_at_t(
            rows,
            league=league,
            bdl_game_id=bdl_game_id,
            bdl_player_id=bdl_player_id,
            market=market,
            as_of=as_of,
            exclude_exact_t=exclude_exact_t,
        )
    return values


def _optional_odds(record: object, key: str) -> int | None:
    try:
        value = record[key]  # type: ignore[index]
    except (KeyError, IndexError):
        return None
    if value is None:
        return None
    return int(value)


def _snapshot_from_record(record: object) -> PropSnapshot:
    line = record["line"]  # type: ignore[index]
    stamp = record["snapshot_at"]  # type: ignore[index]
    if stamp is not None and not isinstance(stamp, datetime):
        raise PropLineError("snapshot_at must be a timestamp or null")
    return PropSnapshot(
        league=str(record["league"]),  # type: ignore[index]
        bdl_game_id=int(record["bdl_game_id"]),  # type: ignore[index]
        bdl_player_id=int(record["bdl_player_id"]),  # type: ignore[index]
        book_key=str(record["book_key"]),  # type: ignore[index]
        market=str(record["market"]),  # type: ignore[index]
        snapshot_kind=str(record["snapshot_kind"]),  # type: ignore[index]
        snapshot_at=stamp,
        line=float(line),
        over_odds=_optional_odds(record, "over_odds"),
        under_odds=_optional_odds(record, "under_odds"),
        milestone_odds=_optional_odds(record, "milestone_odds"),
    )


async def load_prop_line_snapshots(
    conn: object,
    *,
    league: str,
    seasons: range,
    include_prop_lines: bool,
    include_prop_prices: bool = False,
) -> list[PropSnapshot]:
    """Load prop snapshots for ``seasons``. The line flag must be true.

    The cutoff is not applied here. :func:`prop_line_feature_values` keeps
    a row when ``snapshot_at <= T``, unless the caller drops exact T.
    ``include_prop_prices`` selects the price columns. Off keeps the
    original line-only query.

    Raises:
        PropLineError: ``include_prop_lines`` is false, or prices are
            requested without lines.
    """
    assert_prop_lines_opt_in(include_prop_lines)
    if include_prop_prices and not include_prop_lines:
        raise PropLineError("prop prices require include_prop_lines")
    sql = PROP_SNAPSHOT_PRICE_SQL if include_prop_prices else PROP_SNAPSHOT_SQL
    rows: list[PropSnapshot] = []
    for season in seasons:
        fetched = await conn.fetch(sql, league, season)  # type: ignore[attr-defined]
        for record in fetched:
            rows.append(_snapshot_from_record(record))
    return rows
