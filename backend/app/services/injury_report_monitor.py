"""Watch official injury-report fetches and make failures visible.

The source name is ``injuries_nba_official``. T is tip-off minus 3
hours, the same instant as ``decision_time`` and ``game_as_of``.

A fetch failure, a CDN block, or a timeout is written to
``source_refreshes.error`` and logged at ERROR on a game day. A report
that should already exist at T, and does not, is also ERROR. A NOT YET
SUBMITTED rate at or above ``NYS_RATE_ALERT_THRESHOLD`` inside the
three hours before tip is WARNING.

After a paused fetch the next wait is at least one second, doubles,
and never shrinks. That branch does not request another URL and does
not load the slate. ``unmatched_name_rate_alert`` does not emit a rate.
``ambiguous`` counts with ``unmatched`` as an unresolved non-G-League
name. ``ingest_fetch_results`` loads one player catalog for that job.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import asyncpg

from app.services.injury_report_fetcher import (
    BACKOFF_CAP_SECONDS,
    MIN_GAP_SECONDS,
    Clock,
)
from app.services.injury_report_ingest import (
    LEAGUE,
    OFFICIAL_SOURCE,
    record_official_refresh_error,
)
from app.services.injury_report_slots import decision_time, report_slot
from app.services.injury_report_types import Blocked, Failed, RunReport

logger = logging.getLogger(__name__)

# Half the rows on one report still say NOT YET SUBMITTED.
# One club on a full slate stays under this. The SPO-150 layout B
# file is 1 of 4 rows (0.25) and must not alert.
NYS_RATE_ALERT_THRESHOLD = 0.5

# The window starts at T (tip minus 3 hours) and ends at tip.
# Before T, unpublished clubs are normal. At tip the window closes.
CLOSE_TO_TIP = timedelta(hours=3)

# The NOT YET SUBMITTED rate is stored in source_refreshes.error for now.
# No reader uses error today (readers use complete). A future reader of
# error would mistake this rate for a failure, so the rate should get
# its own column at the next migration.
_NYS_RATE_PREFIX = "not_yet_submitted_rate="


@dataclass(frozen=True)
class PauseState:
    """How long the next paused fetch must wait.

    ``consecutive`` is the number of paused runs in a row.
    ``last_wait`` is the seconds slept after the previous one.
    A clean run replaces this with zeros.
    """

    consecutive: int = 0
    last_wait: float = 0.0


# Non-G-League misses. ``ambiguous`` is unresolved the same way
# ``unmatched`` is. The G League variants stay out of this rate.
_UNRESOLVED_NAME_METHODS = frozenset({"unmatched", "ambiguous"})


def unresolved_name_count(methods: Sequence[str | None]) -> int:
    """How many methods are a non-G-League miss.

    ``unresolved_name_count`` is the numerator for a future unmatched
    rate. ``ambiguous`` counts with ``unmatched``. ``unmatched_g_league``
    and ``ambiguous_g_league`` do not. A null method is not measured.

    Args:
        methods: Stored ``match_method`` values. G League rows are
            omitted by the caller.

    Returns:
        The number of unresolved names.
    """
    return sum(method in _UNRESOLVED_NAME_METHODS for method in methods)


def unmatched_name_rate_alert(*, match_method_populated: bool) -> None:
    """Hook for the unmatched non-G-League name rate.

    ``unmatched_name_rate_alert`` returns None and does not log.
    When ``match_method_populated`` is false, stored rows have no
    ``match_method`` and there is nothing to measure. When it is true
    this still returns None. The rate is not emitted. When it is
    computed, ``unresolved_name_count`` counts ``ambiguous`` with
    ``unmatched``.

    Args:
        match_method_populated: True when rows already have a method.

    Returns:
        None.
    """
    if not match_method_populated:
        return None
    return None


def fetch_failure_text(report: RunReport) -> str | None:
    """Short error for a paused or failed fetch.

    A missing file (tag ``missing``) is not a failure. The CDN uses
    403 for a report that is not posted yet. The text has no URL.

    Args:
        report: One fetch ``RunReport``.

    Returns:
        ``fetch timeout``, ``fetch http <status>``, ``fetch blocked:
        <reason>``, ``fetch paused``, or None when the run is clean.
    """
    if not isinstance(report, RunReport):
        return None
    text: str | None = None
    for item in report.results:
        if isinstance(item, Failed):
            if item.kind == "timeout" or item.status is None:
                text = "fetch timeout"
            else:
                text = f"fetch http {item.status}"
        elif isinstance(item, Blocked):
            text = f"fetch blocked: {item.reason}"
    if text is not None:
        return text
    if report.paused:
        return "fetch paused"
    return None


def next_pause(state: PauseState, report: RunReport) -> tuple[PauseState, float]:
    """Seconds to wait before another fetch after ``report``.

    A block or a paused error waits at least ``MIN_GAP_SECONDS``.
    The wait doubles and stops growing at ``BACKOFF_CAP_SECONDS``.
    It is never shorter than ``state.last_wait``. A run that is not a
    failure returns a zero state and a wait of 0.

    Args:
        state: The wait left by the previous paused run.
        report: The run that just finished.

    Returns:
        The next state and the seconds the caller must sleep.
    """
    if fetch_failure_text(report) is None:
        return PauseState(), 0.0
    consecutive = state.consecutive + 1
    raw = MIN_GAP_SECONDS * (2 ** (consecutive - 1))
    if raw < MIN_GAP_SECONDS:
        raw = MIN_GAP_SECONDS
    if raw > BACKOFF_CAP_SECONDS:
        raw = BACKOFF_CAP_SECONDS
    if raw < state.last_wait:
        raw = state.last_wait
    return PauseState(consecutive=consecutive, last_wait=raw), raw


async def pause_after_failure(
    clock: Clock,
    state: PauseState,
    report: RunReport,
) -> PauseState:
    """Sleep the post-run wait, then return the new state.

    A clean ``report`` does not sleep. The wait comes from
    ``next_pause``. Tests pass ``FakeClock`` and read ``sleeps``.

    Args:
        clock: Sleep implementation. Tests pass ``FakeClock``.
        state: The previous pause.
        report: The run that just finished.

    Returns:
        The state to keep until the next run.
    """
    updated, delay = next_pause(state, report)
    if delay > 0:
        await clock.sleep(delay)
    return updated


def nys_rate_is_high(rate: float | None) -> bool:
    """True when ``rate`` is at or above ``NYS_RATE_ALERT_THRESHOLD``.

    Args:
        rate: NOT YET SUBMITTED rows divided by all rows. None is not high.

    Returns:
        True at 0.50 and above.
    """
    return rate is not None and rate >= NYS_RATE_ALERT_THRESHOLD


def close_to_tip(now: datetime, tip: datetime) -> bool:
    """True from T until tip, not including tip.

    T is ``tip`` minus ``CLOSE_TO_TIP`` (3 hours). That is the same
    instant as ``decision_time``.

    Args:
        now: Aware clock.
        tip: Aware tip-off.

    Returns:
        True when ``now`` is inside ``[T, tip)``.

    Raises:
        ValueError: ``now`` or ``tip`` has no timezone.
    """
    if now.tzinfo is None or tip.tzinfo is None:
        raise ValueError("now and tip must be timezone-aware")
    start = tip.astimezone(timezone.utc) - CLOSE_TO_TIP
    moment = now.astimezone(timezone.utc)
    end = tip.astimezone(timezone.utc)
    return start <= moment < end


def alert_game_day_fetch_failure(error: str) -> None:
    """Log a game-day fetch failure at ERROR.

    Args:
        error: Short text from ``fetch_failure_text`` or an exception
            type name. No player name and no URL.
    """
    logger.error("injury report fetch failed on a game day (%s)", error)


def alert_missing_t_time_report(*, now: datetime, tip: datetime, present: bool) -> None:
    """Log ERROR when the report due at T is not stored.

    The window is ``[T, tip)``. Before T the file is not due. At tip
    and after, this game no longer logs. The line names the slot
    instant and does not name a player.

    Args:
        now: Aware clock.
        tip: Aware tip-off.
        present: True when a complete refresh exists for that slot.
    """
    if present or not close_to_tip(now, tip):
        return
    slot_at = report_slot(decision_time(tip)).instant.astimezone(timezone.utc)
    logger.error(
        "injury report missing at T slot=%s",
        slot_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def alert_high_nys_rate(*, now: datetime, tip: datetime, rate: float | None) -> None:
    """Log WARNING when the NOT YET SUBMITTED rate is high close to tip.

    Quiet before T, at tip, and when the rate is under
    ``NYS_RATE_ALERT_THRESHOLD``. The line is the rate only.

    Args:
        now: Aware clock.
        tip: Aware tip-off.
        rate: NOT YET SUBMITTED rows divided by all rows.
    """
    if not close_to_tip(now, tip) or not nys_rate_is_high(rate):
        return
    logger.warning(
        "injury report not_yet_submitted rate %.2f is high close to tip",
        rate,
    )


async def last_successful_official_refresh(
    conn: asyncpg.Connection,
    *,
    league: str = LEAGUE,
) -> datetime | None:
    """Newest complete official-report refresh, or None.

    ``last_successful_official_refresh`` ignores rows with
    ``complete`` false. A newer failure does not hide an older
    success. A complete row that later stored an error still counts,
    because the rows from that minute were written.

    Args:
        conn: An open connection.
        league: League code. The default is ``nba``.

    Returns:
        Aware ``refreshed_at``, or None when no complete row exists.
    """
    return await conn.fetchval(
        """
        SELECT max(refreshed_at)
        FROM source_refreshes
        WHERE league = $1 AND source = $2 AND complete
        """,
        league,
        OFFICIAL_SOURCE,
    )


async def read_last_successful_official_refresh() -> datetime | None:
    """Last success through the process pool.

    A pool that is not open returns None. This does not open a pool
    and does not log a URL. A query problem logs the exception type
    and returns None.

    Returns:
        Aware ``refreshed_at``, or None.
    """
    from app.services.db import db_service

    if not db_service.is_connected or db_service._pool is None:
        return None
    try:
        async with db_service._pool.acquire() as conn:
            return await last_successful_official_refresh(conn)
    except Exception as exc:
        logger.warning(
            "injury report last success unreadable (%s)",
            type(exc).__name__,
        )
        return None


async def nys_rate_at(
    conn: asyncpg.Connection,
    report_at: datetime,
    *,
    league: str = LEAGUE,
) -> float | None:
    """NOT YET SUBMITTED rows divided by every row at ``report_at``.

    Args:
        conn: An open connection.
        report_at: The report minute.
        league: League code. The default is ``nba``.

    Returns:
        A fraction from 0 to 1, or None when that minute has no rows.
    """
    row = await conn.fetchrow(
        """
        SELECT count(*)::int AS total,
               count(*) FILTER (WHERE not_yet_submitted)::int AS nys
        FROM nba_injury_report_rows
        WHERE league = $1 AND report_at = $2
        """,
        league,
        report_at,
    )
    if row is None or int(row["total"]) <= 0:
        return None
    return int(row["nys"]) / int(row["total"])


async def write_nys_rate(
    conn: asyncpg.Connection,
    *,
    refreshed_at: datetime,
    rate: float,
    league: str = LEAGUE,
) -> None:
    """Store the rate on a complete row that has no real error.

    The text is ``not_yet_submitted_rate=0.XX``. A row whose ``error``
    is already a failure string is left alone. ``complete`` and the
    counts are not changed. No row is inserted when the refresh is
    missing.

    Args:
        conn: An open connection.
        refreshed_at: The report minute, matching ``source_refreshes``.
        rate: Fraction from ``nys_rate_at``.
        league: League code. The default is ``nba``.
    """
    text = f"{_NYS_RATE_PREFIX}{rate:.2f}"
    await conn.execute(
        """
        UPDATE source_refreshes
        SET error = $4
        WHERE league = $1
          AND source = $2
          AND refreshed_at = $3
          AND complete
          AND (error IS NULL OR error LIKE 'not_yet_submitted_rate=%')
        """,
        league,
        OFFICIAL_SOURCE,
        refreshed_at,
        text,
    )


async def note_nys_rate(
    conn: asyncpg.Connection,
    *,
    report_at: datetime,
    now: datetime,
    tips: list[datetime],
    league: str = LEAGUE,
) -> float | None:
    """Write the rate and alert once when it is high close to a tip.

    Args:
        conn: An open connection.
        report_at: The report minute.
        now: Aware clock used for the close-to-tip window.
        tips: Aware tip-offs. Empty does not alert.
        league: League code. The default is ``nba``.

    Returns:
        The rate, or None when that minute has no rows.
    """
    rate = await nys_rate_at(conn, report_at, league=league)
    if rate is None:
        return None
    await write_nys_rate(conn, refreshed_at=report_at, rate=rate, league=league)
    for tip in tips:
        if close_to_tip(now, tip) and nys_rate_is_high(rate):
            alert_high_nys_rate(now=now, tip=tip, rate=rate)
            break
    return rate


async def t_time_report_present(
    conn: asyncpg.Connection,
    tip: datetime,
    *,
    league: str = LEAGUE,
) -> bool:
    """True when a complete refresh exists for the slot at T.

    T is ``decision_time(tip)``. The slot instant is the file
    ``report_slot`` would fetch at that moment.

    Args:
        conn: An open connection.
        tip: Aware tip-off.
        league: League code. The default is ``nba``.

    Returns:
        True when that slot has ``complete`` true.
    """
    slot_at = report_slot(decision_time(tip)).instant.astimezone(timezone.utc)
    found = await conn.fetchval(
        """
        SELECT 1
        FROM source_refreshes
        WHERE league = $1
          AND source = $2
          AND complete
          AND refreshed_at = $3
        """,
        league,
        OFFICIAL_SOURCE,
        slot_at,
    )
    return found is not None


async def alert_missing_slots(
    conn: asyncpg.Connection,
    *,
    now: datetime,
    tips: list[datetime],
) -> int:
    """Log each distinct missing T-time slot once.

    Tips that share a slot share one line. A tip is logged only while
    ``now`` is inside ``[T, tip)``. Before T the file is not due. At
    tip and after, that game is quiet. This reads ``source_refreshes``
    and does not call the CDN.

    Args:
        conn: An open connection.
        now: Aware clock.
        tips: Aware tip-offs.

    Returns:
        How many distinct slots were missing.
    """
    missing = 0
    seen: set[datetime] = set()
    for tip in tips:
        if not close_to_tip(now, tip):
            continue
        slot_at = report_slot(decision_time(tip)).instant.astimezone(timezone.utc)
        if slot_at in seen:
            continue
        seen.add(slot_at)
        if await t_time_report_present(conn, tip):
            continue
        missing += 1
        alert_missing_t_time_report(now=now, tip=tip, present=False)
    return missing


async def _tips_on_slate(
    conn: asyncpg.Connection,
    moment: datetime,
    *,
    league: str = LEAGUE,
) -> list[datetime]:
    """Non-postponed tip instants on the Eastern date of ``moment``."""
    from app.services.slate_date import nba_slate_date

    slate = date.fromisoformat(nba_slate_date(moment)[0])
    rows = await conn.fetch(
        """
        SELECT datetime_utc
        FROM games
        WHERE league = $1
          AND date = $2
          AND datetime_utc IS NOT NULL
          AND COALESCE(postponed, false) = false
        ORDER BY datetime_utc
        """,
        league,
        slate,
    )
    return [row["datetime_utc"] for row in rows]


@asynccontextmanager
async def _connection(
    conn: asyncpg.Connection | None,
) -> AsyncIterator[asyncpg.Connection | None]:
    """Yield ``conn``, or a pooled connection, or None when no pool is open."""
    if conn is not None:
        yield conn
        return
    from app.services.db import db_service

    pool = db_service._pool
    if not db_service.is_connected or pool is None:
        yield None
        return
    async with pool.acquire() as owned:
        yield owned


async def observe_fetch_exception(
    exc: BaseException,
    *,
    moment: datetime,
    game_day: bool,
    clock: Clock,
    pause: PauseState,
    conn: asyncpg.Connection | None = None,
) -> PauseState:
    """Record a fetch that raised, then wait.

    The stored error is ``fetch`` plus the exception type name. The
    exception text is not stored. This does not load the slate and
    does not start another request. Off a game day it returns
    ``pause`` unchanged.

    Args:
        exc: The exception from ``fetch_current_slot``.
        moment: Job clock, stored as ``refreshed_at``.
        game_day: True when today's slate has a game.
        clock: Sleep implementation.
        pause: The previous pause.
        conn: Optional connection. None uses the process pool.

    Returns:
        The next pause state.
    """
    if not game_day:
        return pause
    error = f"fetch {type(exc).__name__}"
    alert_game_day_fetch_failure(error)
    async with _connection(conn) as owned:
        if owned is not None:
            await record_official_refresh_error(
                owned,
                refreshed_at=moment,
                error=error,
            )
    paused = RunReport(results=(), paused=True, requests_made=0)
    return await pause_after_failure(clock, pause, paused)


async def observe_current_fetch(
    report: object,
    *,
    moment: datetime,
    game_day: bool,
    clock: Clock,
    pause: PauseState,
    conn: asyncpg.Connection | None = None,
    outcomes: list | None = None,
) -> PauseState:
    """Record one game-day fetch and wait when it failed.

    A value that is not a ``RunReport`` is ignored, so a test double
    does not sleep and does not write. A failure is written at
    ``moment``, logged, and followed by ``pause_after_failure``.
    That branch does not read ``games`` and does not request another
    URL. A clean run resets the pause, then writes NOT YET SUBMITTED
    rates for stored outcomes and checks T-time slots.

    Args:
        report: The fetch ``RunReport``, or anything else to ignore.
        moment: Job clock. Fetch failures use this as ``refreshed_at``.
        game_day: True when today's slate has a game.
        clock: Sleep implementation. Tests pass ``FakeClock``.
        pause: The previous pause.
        conn: Optional connection. None uses the process pool.
        outcomes: Ingest results for PDFs this run stored. None is
            treated as none stored.

    Returns:
        The next pause state.
    """
    if not isinstance(report, RunReport) or not game_day:
        return pause
    text = fetch_failure_text(report)
    if text is not None:
        alert_game_day_fetch_failure(text)
        async with _connection(conn) as owned:
            if owned is not None:
                await record_official_refresh_error(
                    owned,
                    refreshed_at=moment,
                    error=text,
                )
        return await pause_after_failure(clock, pause, report)

    updated = await pause_after_failure(clock, pause, report)
    async with _connection(conn) as owned:
        if owned is None:
            return updated
        tips = await _tips_on_slate(owned, moment)
        await alert_missing_slots(owned, now=moment, tips=tips)
        for outcome in outcomes or []:
            report_at = getattr(outcome, "report_at", None)
            tag = getattr(outcome, "tag", None)
            if tag == "failed" or not isinstance(report_at, datetime):
                continue
            await note_nys_rate(
                owned,
                report_at=report_at,
                now=moment,
                tips=tips,
            )
    return updated
