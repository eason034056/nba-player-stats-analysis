"""Map a decision time to one official NBA injury-report PDF URL.

The public CDN is ``https://ak-static.cms.nba.com/referee/injury/``.
Times in the filename are US Eastern wall-clock times.

Two filename patterns:

- Hour files, through the morning of 2025-12-22. ``HHAM`` / ``HHPM`` is the
  report published at HH:30. ``03PM`` is the 3:30 PM report.
- Minute files, from 2025-12-22 09:00 ET. ``HH_MMAM`` / ``HH_MMPM`` is that
  exact quarter hour. A file stamped at exactly T is a few seconds late,
  so a decision at 4:00 PM uses ``03_45PM``.

``report_slot`` is the exact file for a decision time. ``choose_posted_report``
is the backfill fallback used when that file is missing: the newest earlier
file inside ``FALLBACK_WINDOW`` (24 hours), and never a file after the
decision time. Both are pure. They do not touch the network or the clock.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
UTC = timezone.utc

# First instant that uses the minute filename. A decision at this instant
# still uses the hour file: the 09:00 file is the first minute-format file
# and, like every file stamped at exactly T, is a few seconds late.
MINUTE_FORMAT_START = datetime(2025, 12, 22, 9, 0, tzinfo=EASTERN)

CDN_BASE = "https://ak-static.cms.nba.com/referee/injury/"

# 2018-19 and 2019-20 are out of scope. 2020 is the 2020-21 season.
EARLIEST_SEASON_START_YEAR = 2020

# How far before T a missing exact file may look. The walk starts at the
# exact slot and steps backward, so the same Eastern date comes first and
# the previous evening comes after that. 24 hours reaches that previous
# evening and stops. A file after T is not a candidate.
FALLBACK_WINDOW = timedelta(hours=24)

# 24 hours of quarter-hour files is 96 names. One extra step reaches the
# floor of the window. A walk that uses every step without reaching that
# floor is truncated, not a finished miss.
CANDIDATE_STEP_CAP = 97

_SEASON = re.compile(r"(\d{4})(?:-(\d{2}|\d{4}))?")
_HOUR_MARKS = frozenset({30})
_MINUTE_MARKS = frozenset({0, 15, 30, 45})


@dataclass(frozen=True)
class SlotKey:
    """One injury-report file.

    ``instant`` is the report's nominal Eastern publish time (HH:30 for an
    hour file, the quarter hour for a minute file). ``format_name`` is
    ``hour`` or ``minute``. ``filename`` is the CDN object name.
    ``url`` is ``CDN_BASE`` plus that name.

    Call ``report_slot`` to build one. Do not assemble the filename by hand.
    """

    instant: datetime
    format_name: str
    filename: str
    url: str


def _as_eastern(moment: datetime) -> datetime:
    """Eastern wall time of an aware instant.

    A naive datetime is refused. Callers pass ``games.datetime_utc`` or
    ``datetime.now(timezone.utc)``.
    """
    if moment.tzinfo is None:
        raise ValueError("decision time must be timezone-aware")
    return moment.astimezone(EASTERN)


def _latest_mark(moment: datetime, marks: frozenset[int], *, inclusive: bool) -> datetime:
    """Latest Eastern minute in ``marks`` at or before ``moment``.

    ``inclusive`` false steps one microsecond back first, so a decision
    that lands on a mark does not select that mark. The walk is in UTC.
    Subtracting a minute from an Eastern datetime inside the spring-forward
    gap produces a wall clock of 2:30 whose UTC instant is later, not
    earlier. UTC instants do not land on that missing 2:30, and both
    fall-back 1:30s stay distinct.
    """
    cursor = _as_eastern(moment).astimezone(UTC)
    if not inclusive:
        cursor -= timedelta(microseconds=1)
    cursor = cursor.replace(second=0, microsecond=0)
    for _ in range(180):
        local = cursor.astimezone(EASTERN)
        if local.minute in marks:
            return local
        cursor -= timedelta(minutes=1)
    raise RuntimeError("no injury-report slot within 3 hours of the decision time")


def _clock_token(slot: datetime, *, with_minute: bool) -> str:
    """12-hour token. Midnight is ``12AM``. Noon is ``12PM``. Hours are zero-padded."""
    suffix = "AM" if slot.hour < 12 else "PM"
    hour12 = slot.hour % 12 or 12
    if with_minute:
        return f"{hour12:02d}_{slot.minute:02d}{suffix}"
    return f"{hour12:02d}{suffix}"


def report_slot(moment: datetime) -> SlotKey:
    """The injury-report file that is already posted at ``moment``.

    Hour files apply when ``moment`` is at or before
    ``MINUTE_FORMAT_START`` (2025-12-22 09:00 ET). The file is the latest
    HH:30 at or before ``moment``. ``moment`` of 4:00 PM ET is ``03PM``.

    Minute files apply after that instant. The file is the latest
    15-minute mark strictly before ``moment``, because the file stamped
    at exactly ``moment`` is a few seconds late. ``moment`` of 4:00 PM ET
    is ``03_45PM``.

    Args:
        moment: Aware decision time. UTC and Eastern both work.

    Returns:
        The ``SlotKey`` for that file.

    Raises:
        ValueError: ``moment`` has no timezone.
    """
    local = _as_eastern(moment)
    if local <= MINUTE_FORMAT_START:
        slot = _latest_mark(local, _HOUR_MARKS, inclusive=True)
        format_name = "hour"
    else:
        slot = _latest_mark(local, _MINUTE_MARKS, inclusive=False)
        if slot < MINUTE_FORMAT_START:
            slot = _latest_mark(local, _HOUR_MARKS, inclusive=True)
            format_name = "hour"
        else:
            format_name = "minute"
    filename = (
        f"Injury-Report_{slot.strftime('%Y-%m-%d')}_"
        f"{_clock_token(slot, with_minute=format_name == 'minute')}.pdf"
    )
    return SlotKey(
        instant=slot,
        format_name=format_name,
        filename=filename,
        url=f"{CDN_BASE}{filename}",
    )


def decision_time(tip_utc: datetime) -> datetime:
    """T for one tip: ``tip_utc`` minus 3 hours.

    This is the same subtraction as ``game_as_of`` in migration 005
    (``datetime_utc - 3 hours``). A null tip is not passed here. The SQL
    that reads ``games`` drops those rows.

    Args:
        tip_utc: Aware tip instant from ``games.datetime_utc``.

    Returns:
        The aware UTC instant three hours earlier.

    Raises:
        ValueError: ``tip_utc`` has no timezone.
    """
    if tip_utc.tzinfo is None:
        raise ValueError("tip must be timezone-aware")
    return tip_utc.astimezone(UTC) - timedelta(hours=3)


def slots_for_tips(tips: list[datetime] | tuple[datetime, ...]) -> list[SlotKey]:
    """One slot per distinct URL, sorted by URL.

    Several games that tip together share one T and one file. The caller
    fetches the returned list once. Order is the URL so a dry run is stable.

    Args:
        tips: Aware tip instants. Empty is allowed.

    Returns:
        Deduplicated slots, URL order.
    """
    by_url: dict[str, SlotKey] = {}
    for tip in tips:
        slot = report_slot(decision_time(tip))
        by_url.setdefault(slot.url, slot)
    return [by_url[url] for url in sorted(by_url)]


def parse_season_start_year(text: str) -> int:
    """Start year of a season label.

    ``2020-21`` and ``2020`` are both the 2020-21 season. A label whose
    second year is not the next year is refused. A start year before
    ``EARLIEST_SEASON_START_YEAR`` (2020) is refused. 2018-19 and 2019-20
    are out of scope.

    Args:
        text: ``YYYY`` or ``YYYY-YY`` or ``YYYY-YYYY``.

    Returns:
        The season start year, such as 2021.

    Raises:
        ValueError: the text is not a season, or the season is too early.
    """
    match = _SEASON.fullmatch(text.strip())
    if match is None:
        raise ValueError(f"season must look like 2021-22, got {text!r}")
    year = int(match.group(1))
    end = match.group(2)
    if end is not None:
        if len(end) == 2:
            end_year = (year // 100) * 100 + int(end)
            if end_year < year:
                end_year += 100
        else:
            end_year = int(end)
        if end_year != year + 1:
            raise ValueError(f"season span must be one year, got {text!r}")
    if year < EARLIEST_SEASON_START_YEAR:
        raise ValueError(
            f"seasons before {EARLIEST_SEASON_START_YEAR}-"
            f"{(EARLIEST_SEASON_START_YEAR + 1) % 100:02d} are out of scope"
        )
    return year


@dataclass(frozen=True)
class PostedChoice:
    """What the fallback resolver decided for one decision time.

    ``kind`` is ``use`` (ingest ``chosen``), ``probe`` (fetch ``probe``
    next), or ``miss`` (every candidate in the window is missing).
    ``report_at`` is ``chosen.instant`` and is never after the decision
    time. ``exact`` is the file ``report_slot`` names for that time.
    """

    kind: Literal["use", "probe", "miss"]
    exact: SlotKey
    chosen: SlotKey | None
    report_at: datetime | None
    probe: SlotKey | None
    truncated: bool = False


def candidate_slots(
    moment: datetime, *, window: timedelta = FALLBACK_WINDOW
) -> tuple[SlotKey, ...]:
    """Exact slot for ``moment``, then earlier slots, newest first.

    Every candidate's instant is at or before ``moment`` and not older
    than ``moment - window``. The first item is ``report_slot(moment)``.
    The next item is the file that function would name one instant
    earlier, and so on. Hour files step one hour. Minute files step
    15 minutes. A file published after ``moment`` is not included.

    Args:
        moment: Aware decision time.
        window: How far back to look. The default is 24 hours.

    Returns:
        At least the exact slot.

    Raises:
        ValueError: ``moment`` has no timezone.
    """
    exact = report_slot(moment)
    moment_utc = _as_eastern(moment).astimezone(UTC)
    floor = moment_utc - window
    found: list[SlotKey] = [exact]
    seen = {exact.url}
    cursor_utc = exact.instant.astimezone(UTC)
    # Subtract in UTC, the same way ``_latest_mark`` walks. Subtracting a
    # microsecond from an Eastern instant at 03:00 on a spring-forward
    # morning names 02:59, which does not exist. zoneinfo turns that into
    # an instant after T, and the walk then stops.
    for _ in range(CANDIDATE_STEP_CAP):
        earlier = report_slot(cursor_utc - timedelta(microseconds=1))
        earlier_utc = earlier.instant.astimezone(UTC)
        if earlier_utc > moment_utc or earlier_utc < floor:
            break
        cursor_utc = earlier_utc
        if earlier.url in seen:
            # Fall-back repeats a wall clock and both copies share one
            # filename. Keep stepping. Stopping here would drop the
            # previous evening.
            continue
        found.append(earlier)
        seen.add(earlier.url)
    return tuple(found)


def choose_posted_report(
    moment: datetime,
    known: Mapping[str, str],
    *,
    window: timedelta = FALLBACK_WINDOW,
) -> PostedChoice:
    """Pick the newest already-posted file at or before ``moment``.

    ``known`` maps a candidate URL to ``stored`` or ``missing``. A URL
    that is absent is unknown. The walk is newest first, starting at
    the exact slot. A stored exact file wins and earlier files are not
    considered. A missing exact file yields the newest stored candidate
    inside the window. An unknown candidate is returned as ``probe`` so
    the caller fetches that one next. When every candidate is missing,
    the result is ``miss``.

    A URL in ``known`` whose slot is after ``moment`` is ignored. It is
    not in ``candidate_slots``.

    Args:
        moment: Aware decision time T.
        known: URL to ``stored`` or ``missing``.
        window: Passed to ``candidate_slots``.

    Returns:
        A ``PostedChoice``. ``report_at`` is set only when ``kind`` is ``use``.

    Raises:
        ValueError: ``moment`` has no timezone, or a known status is not
            ``stored`` or ``missing``.
    """
    slots = candidate_slots(moment, window=window)
    exact = slots[0]
    for slot in slots:
        state = known.get(slot.url)
        if state is None:
            return PostedChoice(
                kind="probe",
                exact=exact,
                chosen=None,
                report_at=None,
                probe=slot,
            )
        if state == "stored":
            return PostedChoice(
                kind="use",
                exact=exact,
                chosen=slot,
                report_at=slot.instant,
                probe=None,
            )
        if state != "missing":
            raise ValueError(f"known status must be stored or missing, got {state!r}")
    return PostedChoice(
        kind="miss",
        exact=exact,
        chosen=None,
        report_at=None,
        probe=None,
        truncated=len(slots) == CANDIDATE_STEP_CAP + 1,
    )
