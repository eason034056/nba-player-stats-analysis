"""Opt-in prop line for one player-game market, visible only strictly before T.

``build_dataset`` calls this only when ``--include-prop-lines`` is set.
The default export does not call it, and the default column list does not
change. The placeholder-opener flag is not an argument here. A prop row
stamped at tip, or stamped exactly at T, is not a feature.

The grade rule in ``baseline.line_visible_at_t`` is ``snapshot_at <= T``.
This feature rule is stricter: ``snapshot_at < T``. Exactly T is out.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from app.ml.baseline import KIND_RANK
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


def prop_line_column(market: str) -> str:
    """Return the feature column for one catalog market's own line."""
    if market not in CATALOG_MARKETS:
        raise PropLineError(f"{market} is not a catalog market")
    return f"prop_line_{market}"


def prop_line_column_names() -> tuple[str, ...]:
    """Feature columns added when ``--include-prop-lines`` is on, in catalog order."""
    return tuple(prop_line_column(market) for market in CATALOG_MARKETS)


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


def _require_aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise PropLineError(f"{name} must be timezone-aware")


def snapshot_strictly_before_t(
    snapshot_at: datetime | None,
    as_of: datetime | None,
) -> bool:
    """Return whether one prop snapshot is strictly before T.

    Exactly T is false. One microsecond before T is true. A missing
    timestamp is false. Time zones are compared as UTC instants.

    The placeholder-opener flag is not an argument. This function cannot
    admit a tip-stamped row.

    Raises:
        PropLineError: a present timestamp has no timezone.
    """
    if snapshot_at is None or as_of is None:
        return False
    _require_aware(snapshot_at, "snapshot_at")
    _require_aware(as_of, "as_of")
    return snapshot_at.astimezone(UTC) < as_of.astimezone(UTC)


def _rank(row: PropSnapshot) -> tuple[datetime, int, float]:
    if row.snapshot_at is None:
        raise PropLineError("a visible prop line has no timestamp")
    if row.snapshot_kind not in KIND_RANK:
        raise PropLineError(f"unknown snapshot_kind {row.snapshot_kind!r}")
    return (row.snapshot_at, KIND_RANK[row.snapshot_kind], row.line)


def median_prop_line_before_t(
    rows: Sequence[PropSnapshot],
    *,
    league: str,
    bdl_game_id: int,
    bdl_player_id: int,
    market: str,
    as_of: datetime,
) -> float | None:
    """Return the median of the latest pre-T line per book for one market.

    A row counts only when its market is ``market`` and
    :func:`snapshot_strictly_before_t` is true. Each book keeps one row:
    the latest timestamp, then closing over live over opening on a tie.
    No eligible book returns None, not zero.

    Args:
        rows: Snapshots for any game. Other games, players, and markets
            are ignored.
        league: League of the player-game.
        bdl_game_id: Game of the player-game.
        bdl_player_id: Player of the player-game.
        market: The row's own catalog market. Other markets are not read.
        as_of: T for this player-game.

    Raises:
        PropLineError: a timestamp has no timezone, or a kind is not
            opening, live, or closing.
    """
    best: dict[str, PropSnapshot] = {}
    for row in rows:
        if row.league != league or row.bdl_game_id != bdl_game_id or row.bdl_player_id != bdl_player_id:
            continue
        if row.market != market:
            continue
        if row.snapshot_kind not in KIND_RANK:
            raise PropLineError(f"unknown snapshot_kind {row.snapshot_kind!r}")
        if not snapshot_strictly_before_t(row.snapshot_at, as_of):
            continue
        current = best.get(row.book_key)
        if current is None or _rank(row) > _rank(current):
            best[row.book_key] = row
    return median_value([row.line for row in best.values()])


def prop_line_feature_values(
    rows: Sequence[PropSnapshot],
    *,
    league: str,
    bdl_game_id: int,
    bdl_player_id: int,
    as_of: datetime,
) -> dict[str, float | None]:
    """Return one prop-line column per catalog market for this player-game.

    Each column uses only that market's snapshots. A market with no line
    strictly before T is None.
    """
    values: dict[str, float | None] = {}
    for market in CATALOG_MARKETS:
        values[prop_line_column(market)] = median_prop_line_before_t(
            rows,
            league=league,
            bdl_game_id=bdl_game_id,
            bdl_player_id=bdl_player_id,
            market=market,
            as_of=as_of,
        )
    return values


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
    )


async def load_prop_line_snapshots(
    conn: object,
    *,
    league: str,
    seasons: range,
    include_prop_lines: bool,
) -> list[PropSnapshot]:
    """Load prop snapshots for ``seasons``. The flag must be true.

    The cutoff is not applied here. :func:`prop_line_feature_values` keeps
    a row only when its timestamp is strictly before that row's T.

    Raises:
        PropLineError: ``include_prop_lines`` is false.
    """
    assert_prop_lines_opt_in(include_prop_lines)
    rows: list[PropSnapshot] = []
    for season in seasons:
        fetched = await conn.fetch(PROP_SNAPSHOT_SQL, league, season)  # type: ignore[attr-defined]
        for record in fetched:
            rows.append(_snapshot_from_record(record))
    return rows
