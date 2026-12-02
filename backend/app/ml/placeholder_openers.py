"""Exact-at-tip game-odds openers from the placeholder era.

BDL stores ``snapshot_at`` as ``opened_at`` on an opening ``game_odds_snapshots``
row. For older games that timestamp is often the tip itself, not a time the
line was known before tip. The strict rule (``snapshot_at <= T``, T = tip
minus 3 hours) then drops the row.

``placeholder_opener_admitted`` is the only exception. It is true only for
an opening game-odds row whose timestamp equals the game's real tip
(tolerance 0) and whose game date is strictly before the era cutoff.
The caller applies it only when the flag is on. The flag defaults off.
Prop odds are never admitted here.

The era default is ``2026-01-01``. ``docs/decisions/SPO-138/data-model.md``
and the SPO-138k task summary do not measure that day. Game-odds opener
timing is still PENDING. The default needs confirmation on real data.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

DEFAULT_PLACEHOLDER_ERA_BEFORE = date(2026, 1, 1)
PLACEHOLDER_TIP_TOLERANCE = timedelta(0)
TIP_TOLERANCE_SECONDS = 0
UTC = timezone.utc

PLACEHOLDER_ERA_EVIDENCE = (
    "No measured cutoff in docs/decisions/SPO-138/data-model.md or "
    "docs/task-summaries/SPO-138k-ml-game-odds.md. "
    "Game-odds snapshot_at is BDL opened_at, and opening coverage is dated "
    "from 2020-12-23, but neither source says those openers are stamped at "
    "tip before a given day. The prop probe in data-model.md section 1.9 "
    "(two games, 2026-11-15) has opened_at at tip minus 3 hours, and SPO-138k "
    "says that probe is not a measurement of game_odds_snapshots. "
    "docs/decisions/SPO-138/game-odds-opener-timing.md is PENDING. "
    "The default 2026-01-01 is the ticket phrase 'before roughly January 2026'. "
    "It needs confirmation on real data."
)


def _aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"{name} must be timezone-aware")


def placeholder_opener_admitted(
    *,
    source: str,
    snapshot_kind: str,
    snapshot_at: datetime | None,
    tip: datetime | None,
    game_date: date | None,
    era_before: date,
) -> bool:
    """Return whether this row matches the placeholder-opener shape.

    The flag is not an argument. ``opening_game_odds_visible`` calls this
    only after the strict check failed and only when the flag is on.
    A false return leaves the row out.

    Args:
        source: Table name. Only ``game_odds_snapshots`` can match.
            ``player_prop_snapshots`` is false even when the times match.
        snapshot_kind: Must be ``opening``. Live and closing are false.
        snapshot_at: BDL ``opened_at``. NULL is false.
        tip: ``games.datetime_utc``. NULL is false. The New York midnight
            fallback is not a tip and must not be passed here.
        game_date: ``games.date``. NULL is false. The row matches only when
            this date is strictly before ``era_before``.
        era_before: First game date that is outside the placeholder era.

    Returns:
        True when every condition above holds and the UTC instants are
        equal. Tolerance is 0. One microsecond is false.

    Raises:
        ValueError: a present timestamp has no timezone.
    """
    if source != "game_odds_snapshots":
        return False
    if snapshot_kind != "opening":
        return False
    if snapshot_at is None or tip is None or game_date is None:
        return False
    if game_date >= era_before:
        return False
    _aware(snapshot_at, "snapshot_at")
    _aware(tip, "tip")
    gap = abs(snapshot_at.astimezone(UTC) - tip.astimezone(UTC))
    return gap <= PLACEHOLDER_TIP_TOLERANCE


def placeholder_metadata(
    *,
    admit: bool,
    era_before: date,
    era_source: str,
) -> dict[str, object]:
    """Return the provenance block stored on the dataset metadata.

    ``admit`` false means the exception was not applied. The block is still
    written so a later reader can see the flag, the tolerance, and that the
    era date is unconfirmed.
    """
    return {
        "admit": admit,
        "applied": admit,
        "tip_tolerance_seconds": TIP_TOLERANCE_SECONDS,
        "tip_match": (
            "snapshot_at equals games.datetime_utc after both are converted to UTC. "
            "Tolerance is 0. A NULL datetime_utc is not a tip and is not admitted."
        ),
        "era_before": era_before.isoformat(),
        "era_rule": "games.date strictly before era_before",
        "era_source": era_source,
        "era_before_needs_confirmation": True,
        "era_before_evidence": PLACEHOLDER_ERA_EVIDENCE,
        "prop_odds": "player_prop_snapshots are never admitted",
        "kinds": "opening game_odds_snapshots only; live and closing stay out",
    }
