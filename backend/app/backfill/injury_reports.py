"""Backfill the official injury-report PDF that was already posted at T.

T is tip-off minus 3 hours. ``plan_dates`` groups games by ``games.date``
and keeps one slot per distinct T URL. The run fetches those URLs through
``fetch_urls`` with ``recheck_missing=False``. When the exact file is
already stored, that slot is done. When the CDN records a 403 for it,
``resolve_posted_report`` walks earlier slots inside ``FALLBACK_WINDOW``
(24 hours) and uses the newest PDF whose report time is at or before T.
A file after T is never requested. The run builds one player catalog and
passes that same catalog to every ``ingest_report``, including a PDF
chosen by the fallback.

A finished game date is a ``.done`` file under the PDF cache. The
checkpoint table cannot store a new ``data_type`` without a schema change,
and the cache directory is already gitignored. ``--restart-season`` deletes
that season's marker files only. It does not delete cached PDFs. A cached
PDF hides a later change to that same report: the next run, including one
started with ``--restart-season``, reads the file already on disk and does
not ask the CDN again. Delete the PDF and its sidecar to pick up a new
body.

The markers live in the PDF cache, next to those files. Copying a cache
that already has markers onto an empty database skips those dates, because
the run trusts the marker and does not look for rows. Use
``--restart-season`` or a clean cache when the database is new.

``--dry-run`` reads whatever is already cached and does not call the CDN,
does not write rows, refresh records, markers, or new PDFs.
``--dry-run --fetch`` is the coverage estimate: it downloads missing T
files at one request per second and still writes no rows, refreshes, or
markers. ``--no-fetch`` on a real run is cache only.
"""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import asyncpg
import httpx

from app.backfill.writer import season_label
from app.services.injury_report_fetcher import MIN_GAP_SECONDS, Clock, RateLimiter, fetch_urls
from app.services.injury_report_ingest import ingest_report
from app.services.injury_report_match import catalog_from_database
from app.services.injury_report_names import PlayerCatalog
from app.services.injury_report_parser import parse_pdf
from app.services.injury_report_slots import (
    FALLBACK_WINDOW,
    PostedChoice,
    SlotKey,
    candidate_slots,
    choose_posted_report,
    decision_time,
    parse_season_start_year,
    report_slot,
    slots_for_tips,
)
from app.services.injury_report_store import LocalInjuryReportStore
from app.services.injury_report_types import (
    Blocked,
    Failed,
    FetchResult,
    Missing,
    Stored,
)

logger = logging.getLogger(__name__)

# Printed as a word. The run passes one catalog into ingest_report.
MATCH_RATE = "wired"

# Seasons when the command names none. 2024 is 2024-25.
DEFAULT_SEASONS: tuple[int, ...] = (2024, 2025)

# Same filter as injury_report_games.TIPS_SQL. The extra columns are the
# game date (the checkpoint) and the game id (the coverage count).
_GAMES_SQL = """
SELECT bdl_game_id, season, date, datetime_utc
FROM games
WHERE league = $1
  AND season = $2
  AND datetime_utc IS NOT NULL
  AND COALESCE(postponed, false) = false
ORDER BY date, datetime_utc, bdl_game_id
"""


@dataclass(frozen=True)
class GameTip:
    """One scheduled game the backfill will turn into a T slot.

    ``game_date`` is ``games.date``. ``tip`` is ``games.datetime_utc``.
    A postponed game and a game with no tip are not represented here.
    """

    bdl_game_id: int
    season: int
    game_date: date
    tip: datetime


@dataclass(frozen=True)
class DatePlan:
    """The games on one date and the T files those tips share.

    ``slots`` comes from ``slots_for_tips``. It is not every 15-minute file.
    """

    game_date: date
    games: tuple[GameTip, ...]
    slots: tuple[SlotKey, ...]


@dataclass(frozen=True)
class DateCoverage:
    """Counts for one game date. No player names."""

    game_date: date
    games: int
    slots: int
    found: int
    missing: int
    failed: int
    not_attempted: int
    rows_parsed: int
    not_yet_submitted: int


@dataclass(frozen=True)
class SeasonCoverage:
    """Counts for one season. ``match_rate`` is the word ``wired``."""

    season: int
    games: int
    distinct_slots: int
    found: int
    missing: int
    failed: int
    not_attempted: int
    rows_parsed: int
    not_yet_submitted: int
    rows_written: int
    match_rate: str
    missing_dates: tuple[date, ...]
    dates: tuple[DateCoverage, ...]
    requests_made: int
    paused: bool
    pause_reason: str | None
    fetched_urls: tuple[str, ...]
    ingest_calls: int
    unchanged: int
    pause_blocks_run: bool = True


@dataclass(frozen=True)
class _Counted:
    """What one URL contributed. ``kind`` is found, missing, failed, or not_attempted."""

    kind: str
    rows: int
    not_yet_submitted: int
    rows_written: int
    unchanged: bool


def injury_season_list(
    season_flags: Sequence[str] | None,
    positional: Sequence[str],
    restart: Sequence[int],
) -> list[int]:
    """Start years for ``--data injury_reports``.

    ``injury_season_list`` reads the ``--season`` flags and any positional
    years. Each token is one season label (``2024`` or ``2024-25``). When
    both lists are empty and ``restart`` is empty, the result is
    ``DEFAULT_SEASONS``. A year in ``restart`` is included so
    ``--restart-season`` alone still walks that season.

    Args:
        season_flags: Tokens from ``--season``. None means the flag was omitted.
        positional: Tokens from the positional season arguments.
        restart: Start years passed to ``--restart-season``.

    Returns:
        Sorted start years, with no repeats.

    Raises:
        ValueError: A token is not a season, or the season is before 2020-21.
    """
    tokens = list(season_flags or [])
    tokens.extend(positional)
    if not tokens and not restart:
        return list(DEFAULT_SEASONS)
    years = [parse_season_start_year(token) for token in tokens]
    return sorted(set(years) | set(restart))


def plan_dates(games: Sequence[GameTip]) -> tuple[DatePlan, ...]:
    """One plan per game date, oldest date first.

    ``plan_dates`` calls ``slots_for_tips`` on that date's tips only.
    Games that tip together become one slot. The caller fetches the
    slots. It does not build any other filename.

    Args:
        games: Scheduled games. Empty is allowed.

    Returns:
        One ``DatePlan`` per date that has a game.
    """
    grouped: dict[date, list[GameTip]] = {}
    for game in games:
        grouped.setdefault(game.game_date, []).append(game)
    plans: list[DatePlan] = []
    for game_date in sorted(grouped):
        group = tuple(grouped[game_date])
        slots = tuple(slots_for_tips([game.tip for game in group]))
        plans.append(DatePlan(game_date=game_date, games=group, slots=slots))
    return tuple(plans)


def format_coverage(report: SeasonCoverage) -> str:
    """The lines the command prints. Counts and dates only.

    ``format_coverage`` does not read a PDF and does not include a player
    name. ``match_rate`` is the word ``wired``.

    Args:
        report: The season that just finished or paused.

    Returns:
        Several lines, separated by newlines.
    """
    label = season_label(report.season)
    lines = [
        (
            f"{label} games={report.games} slots={report.distinct_slots} "
            f"found={report.found} missing={report.missing} failed={report.failed} "
            f"not_attempted={report.not_attempted} rows_parsed={report.rows_parsed} "
            f"not_yet_submitted={report.not_yet_submitted} "
            f"rows_written={report.rows_written} match_rate={MATCH_RATE} "
            f"requests={report.requests_made}"
        )
    ]
    if report.paused:
        reason = report.pause_reason or "fetcher paused"
        if report.pause_blocks_run:
            lines.append(f"{label} paused: {reason}; later dates were not requested")
        else:
            lines.append(f"{label} paused: {reason}; that date was not finished")
    if report.missing_dates:
        listed = ",".join(day.isoformat() for day in report.missing_dates)
    else:
        listed = "none"
    lines.append(f"{label} missing_dates={listed}")
    for day in report.dates:
        lines.append(
            f"{day.game_date.isoformat()} games={day.games} slots={day.slots} "
            f"found={day.found} missing={day.missing} failed={day.failed} "
            f"not_attempted={day.not_attempted} rows_parsed={day.rows_parsed} "
            f"not_yet_submitted={day.not_yet_submitted}"
        )
    return "\n".join(lines)


def _done_path(root: Path, season: int, game_date: date) -> Path:
    """The marker file for one finished game date. The name is the date."""
    return root / "_checkpoints" / "injury_reports" / str(season) / f"{game_date.isoformat()}.done"


def _is_done(root: Path, season: int, game_date: date) -> bool:
    """True when the marker file exists, can be read, and is not empty.

    A zero-byte file is not finished, the same as a file that cannot be
    read. That date is fetched again. The writer does not publish an
    empty file.
    """
    path = _done_path(root, season, game_date)
    if not path.is_file():
        return False
    try:
        payload = path.read_bytes()
    except OSError:
        return False
    return len(payload) > 0


@dataclass(frozen=True)
class DoneSlotNote:
    """One T slot written on a done marker. Instants, not filenames.

    An old marker has no slot lines. ``_read_done`` then returns an empty
    ``slots`` tuple and the date is still finished.
    """

    exact_at: str
    chosen_at: str
    report_at: str
    kind: str


@dataclass(frozen=True)
class DoneNote:
    """A readable done marker. ``slots`` is empty when the file is pre-fallback."""

    text: str
    slots: tuple[DoneSlotNote, ...]


def _read_done(root: Path, season: int, game_date: date) -> DoneNote | None:
    """Read a done marker. Missing, empty, and unreadable files are None.

    Lines this writer does not know are ignored. A marker from before
    fallback info was added has the count lines only, and ``slots`` is
    empty. That file still means the date is finished.
    """
    path = _done_path(root, season, game_date)
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if not text.strip():
        return None
    notes: list[DoneSlotNote] = []
    for line in text.splitlines():
        if not line.startswith("slot "):
            continue
        fields: dict[str, str] = {}
        for part in line.split()[1:]:
            key, sep, value = part.partition("=")
            if sep:
                fields[key] = value
        notes.append(
            DoneSlotNote(
                exact_at=fields.get("exact_at", ""),
                chosen_at=fields.get("chosen_at", ""),
                report_at=fields.get("report_at", ""),
                kind=fields.get("kind", ""),
            )
        )
    return DoneNote(text=text, slots=tuple(notes))


def _slot_line(slot: SlotKey, choice: PostedChoice | None) -> str:
    """One marker line. The instant identifies the slot. The filename is not written."""
    exact_at = slot.instant.astimezone(timezone.utc).isoformat()
    chosen_at = ""
    report_at = ""
    kind = "unresolved"
    if choice is not None:
        kind = choice.kind
        if choice.kind == "use" and choice.chosen is not None:
            chosen_at = choice.chosen.instant.astimezone(timezone.utc).isoformat()
            stamp = choice.report_at or choice.chosen.instant
            report_at = stamp.astimezone(timezone.utc).isoformat()
    return (
        f"slot exact_at={exact_at} chosen_at={chosen_at} "
        f"report_at={report_at} kind={kind}"
    )


def _mark_done(
    root: Path,
    season: int,
    game_date: date,
    *,
    games: int,
    found: int,
    missing: int,
    failed: int,
    slots: Sequence[SlotKey] = (),
    resolutions: dict[str, PostedChoice] | None = None,
) -> None:
    """Record that this date's T slots are stored or known missing.

    The bytes go to a sibling temp file in the same directory, then
    ``os.replace`` publishes them. Counts stay on the first lines so an
    older reader still sees them. Each slot then records the exact
    instant, the chosen instant, ``report_at``, and the kind.
    """
    path = _done_path(root, season, game_date)
    path.parent.mkdir(parents=True, exist_ok=True)
    choices = resolutions or {}
    lines = [
        f"season={season}",
        f"date={game_date.isoformat()}",
        f"games={games}",
        f"found={found}",
        f"missing={missing}",
        f"failed={failed}",
    ]
    for slot in slots:
        lines.append(_slot_line(slot, choices.get(slot.url)))
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    if not payload.strip():
        raise RuntimeError("done marker payload is empty")
    temporary = path.with_name(path.name + ".partial")
    with temporary.open("wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _reset_season(root: Path, season: int) -> None:
    """Delete one season's marker files. PDFs in the cache stay."""
    folder = root / "_checkpoints" / "injury_reports" / str(season)
    if folder.is_dir():
        shutil.rmtree(folder)


def _pause_reason(item: FetchResult) -> str:
    """A short reason with the filename. The filename is not a player name."""
    name = item.url.rsplit("/", 1)[-1]
    if isinstance(item, Blocked):
        return f"{item.reason} ({name})"
    if isinstance(item, Failed):
        status = "none" if item.status is None else str(item.status)
        return f"{item.kind} {status} ({name})"
    return f"fetcher paused ({name})"


def _urls_for(plans: Sequence[DatePlan]) -> list[str]:
    """T URLs in date order. A URL that two dates share is listed once."""
    ordered: list[str] = []
    seen: set[str] = set()
    for plan in plans:
        for slot in plan.slots:
            if slot.url in seen:
                continue
            seen.add(slot.url)
            ordered.append(slot.url)
    return ordered


def _settled(
    plan: DatePlan,
    by_url: dict[str, FetchResult],
    resolutions: dict[str, PostedChoice],
) -> bool:
    """True when every T slot is resolved.

    An exact stored PDF is resolved. A recorded 403 is resolved when the
    fallback walk finished: it found an earlier PDF (``use``) or the
    window held only misses (``miss``). A 403 whose walk stopped early
    is not resolved, so that date is fetched again.
    """
    if not plan.slots:
        return False
    for slot in plan.slots:
        item = by_url.get(slot.url)
        if isinstance(item, Stored):
            continue
        choice = resolutions.get(slot.url)
        if not isinstance(item, Missing) or choice is None:
            return False
        if choice.kind == "miss":
            # A short list from the step cap is not the whole window.
            # A file still inside 24 hours may exist past that list.
            if choice.truncated:
                return False
            continue
        if choice.kind == "use" and choice.chosen is not None:
            if isinstance(by_url.get(choice.chosen.url), Stored):
                continue
        return False
    return True


def _note_known(known: dict[str, str], url: str, item: FetchResult) -> None:
    """Record a stored PDF or a 403. Other results are left unknown."""
    if isinstance(item, Stored):
        known[url] = "stored"
    elif isinstance(item, Missing):
        known[url] = "missing"


def _decision_moments(games: Sequence[GameTip]) -> dict[str, datetime]:
    """Earliest T for each exact slot URL.

    Several tips can share one file. The earliest T is the tightest
    24-hour window, and ``report_slot`` of that T is still the same file.
    """
    moments: dict[str, datetime] = {}
    for game in games:
        moment = decision_time(game.tip)
        slot = report_slot(moment)
        current = moments.get(slot.url)
        if current is None or moment < current:
            moments[slot.url] = moment
    return moments


def _choice_from_cache(moment: datetime, store: LocalInjuryReportStore) -> PostedChoice:
    """Newest cached PDF at or before ``moment``, without calling the CDN.

    The walk stops at the first URL the cache has never checked. A gap
    is not treated as missing, so a half-finished walk is not a miss.
    """
    known: dict[str, str] = {}
    for slot in candidate_slots(moment):
        got = store.get(slot.url)
        if isinstance(got, Stored):
            known[slot.url] = "stored"
        elif isinstance(got, Missing):
            known[slot.url] = "missing"
        else:
            break
        choice = choose_posted_report(moment, known)
        if choice.kind != "probe":
            return choice
    return choose_posted_report(moment, known)


def _load_cached_slot(
    moment: datetime,
    slot: SlotKey,
    store: LocalInjuryReportStore,
    by_url: dict[str, FetchResult],
    resolutions: dict[str, PostedChoice],
) -> None:
    """Put a cached exact file, or its cached fallback, into ``by_url``."""
    choice = _choice_from_cache(moment, store)
    if choice.kind == "use" and choice.chosen is not None:
        chosen = store.get(choice.chosen.url)
        exact = store.get(slot.url)
        if isinstance(exact, (Stored, Missing)) and slot.url not in by_url:
            by_url[slot.url] = exact
        if isinstance(chosen, Stored) and choice.chosen.url not in by_url:
            by_url[choice.chosen.url] = chosen
        resolutions[slot.url] = choice
        return
    if choice.kind == "miss":
        exact = store.get(slot.url)
        if isinstance(exact, Missing) and slot.url not in by_url:
            by_url[slot.url] = exact
        resolutions[slot.url] = choice


def _counted_url(slot_url: str, resolutions: dict[str, PostedChoice]) -> str:
    """The file a T slot actually used, or the exact URL when it did not fall back."""
    choice = resolutions.get(slot_url)
    if choice is not None and choice.kind == "use" and choice.chosen is not None:
        return choice.chosen.url
    return slot_url


def _slot_kind(
    slot_url: str,
    counted: dict[str, _Counted],
    resolutions: dict[str, PostedChoice],
) -> str:
    """found, missing, failed, or not_attempted for one T slot."""
    item = counted.get(_counted_url(slot_url, resolutions))
    if item is None:
        return "not_attempted"
    return item.kind


async def resolve_posted_report(
    moment: datetime,
    known: dict[str, str],
    fetch: Callable[[str], Awaitable[str | None]],
    *,
    window: timedelta = FALLBACK_WINDOW,
) -> PostedChoice:
    """Fetch unknown candidates until ``choose_posted_report`` stops.

    ``fetch`` is called only for a URL that is not already in ``known``.
    It returns ``stored``, ``missing``, or None. None stops the walk and
    leaves ``kind`` as ``probe``, so the caller does not mark the date
    done. ``known`` is updated in place. A stored PDF and a recorded 403
    stay in ``known`` and are not fetched again.

    Args:
        moment: Decision time T.
        known: URL to ``stored`` or ``missing``. Updated as probes return.
        fetch: One URL. None means the fetcher paused.
        window: How far before T to look. The default is 24 hours.

    Returns:
        The finished choice, or a ``probe`` choice when ``fetch`` stopped.
    """
    while True:
        choice = choose_posted_report(moment, known, window=window)
        if choice.kind != "probe" or choice.probe is None:
            return choice
        status = await fetch(choice.probe.url)
        if status not in {"stored", "missing"}:
            return choice
        known[choice.probe.url] = status


async def _fill_missing_slots(
    plans: Sequence[DatePlan],
    moments: dict[str, datetime],
    by_url: dict[str, FetchResult],
    resolutions: dict[str, PostedChoice],
    *,
    store: LocalInjuryReportStore,
    clock: Clock,
    client: httpx.AsyncClient,
    limiter: RateLimiter,
) -> tuple[int, bool, str | None, tuple[str, ...]]:
    """Walk earlier files for exact slots that came back missing.

    Exact stored files are recorded as ``use`` and are not probed.
    One shared ``limiter`` keeps the 1 second floor after the batch that
    fetched the exact names. A cache hit is not an HTTP call.

    Returns:
        Requests made, whether the walk paused, the pause reason, and
        the URLs passed to ``fetch_urls``.
    """
    known: dict[str, str] = {}
    for url, item in by_url.items():
        _note_known(known, url, item)
    requests_made = 0
    paused = False
    date_paused = False
    pause_reason: str | None = None
    probe_urls: list[str] = []

    async def fetch_one(url: str) -> str | None:
        nonlocal requests_made, paused, date_paused, pause_reason
        probe_urls.append(url)
        one = await fetch_urls(
            [url],
            store=store,
            clock=clock,
            client=client,
            recheck_missing=False,
            limiter=limiter,
        )
        requests_made += one.requests_made
        if one.results:
            got = one.results[-1]
            by_url[got.url] = got
            _note_known(known, got.url, got)
        if one.paused:
            paused = True
            date_paused = True
            if one.results:
                pause_reason = _pause_reason(one.results[-1])
            else:
                pause_reason = "fetcher paused"
            logger.warning("injury report backfill paused (%s)", pause_reason)
            return None
        return known.get(url)

    for plan in plans:
        # A 404, an HTML 403, or a 5xx streak stops this date. It is not
        # a missing file, so it is not recorded and the date is not done.
        # The next date still walks. Stopping the whole run here would
        # make one bad name block every later date on this run and the next.
        date_paused = False
        for slot in plan.slots:
            if date_paused:
                break
            item = by_url.get(slot.url)
            if isinstance(item, Stored):
                resolutions[slot.url] = PostedChoice(
                    kind="use",
                    exact=slot,
                    chosen=slot,
                    report_at=slot.instant,
                    probe=None,
                )
                continue
            if not isinstance(item, Missing):
                continue
            resolutions[slot.url] = await resolve_posted_report(
                moments[slot.url],
                known,
                fetch_one,
            )
    return requests_made, paused, pause_reason, tuple(probe_urls)


async def load_games(
    conn: asyncpg.Connection, season: int, *, league: str = "nba"
) -> list[GameTip]:
    """Scheduled games for one season, oldest tip first.

    ``load_games`` uses the same WHERE as ``tip_times_for_season``. A null
    tip and a postponed game are left out.

    Args:
        conn: An open connection. The caller owns it.
        season: The start year. 2024 is 2024-25.
        league: ``nba``.

    Returns:
        One ``GameTip`` per game that still has a tip.
    """
    rows = await conn.fetch(_GAMES_SQL, league, season)
    return [
        GameTip(
            bdl_game_id=int(row["bdl_game_id"]),
            season=int(row["season"]),
            game_date=row["date"],
            tip=row["datetime_utc"],
        )
        for row in rows
    ]


async def _count_stored(
    conn: asyncpg.Connection,
    stored: Stored,
    *,
    dry_run: bool,
    catalog: PlayerCatalog,
) -> _Counted:
    """Ingest one cached PDF and count the rows the parser saw.

    ``_count_stored`` passes the run's catalog into ``ingest_report``.
    A second call on the same bytes reports ``rows_written`` 0 and
    ``unchanged``. ``dry_run`` still passes the catalog, and ingest
    does not write the match on that tag.
    """
    outcome = await ingest_report(
        conn, stored, dry_run=dry_run, catalog=catalog
    )
    if outcome.tag == "failed":
        return _Counted("failed", 0, 0, outcome.rows_written, False)
    parsed = parse_pdf(stored.path.read_bytes(), filename=stored.path.name)
    if parsed.tag != "ok":
        return _Counted("failed", 0, 0, outcome.rows_written, False)
    return _Counted(
        "found",
        len(parsed.rows),
        parsed.nys_rows,
        outcome.rows_written,
        outcome.tag == "unchanged",
    )


def _report_instant(stored: Stored) -> datetime | None:
    """Title time of a stored PDF, or None when the file does not parse."""
    parsed = parse_pdf(stored.path.read_bytes(), filename=stored.path.name)
    if parsed.tag != "ok":
        return None
    return parsed.report_at


def _drop_titles_after_t(
    moments: dict[str, datetime],
    by_url: dict[str, FetchResult],
    resolutions: dict[str, PostedChoice],
) -> set[str]:
    """Skip a PDF whose title is after every decision time that chose it.

    The filename can sit at or before T while the clock printed on the
    page is later. Ingesting that page would store a report from after T.
    The as-of read hides those rows, and this refuses them before the
    insert. A page that is still on time for another tip is ingested.
    The choice that was too late becomes a probe, so the date is not done.
    """
    accepted: set[str] = set()
    rejected: set[str] = set()
    instants: dict[str, datetime | None] = {}
    for exact_url, choice in list(resolutions.items()):
        if choice.kind != "use" or choice.chosen is None:
            continue
        moment = moments.get(exact_url)
        item = by_url.get(choice.chosen.url)
        if moment is None or not isinstance(item, Stored):
            accepted.add(choice.chosen.url)
            continue
        if choice.chosen.url not in instants:
            instants[choice.chosen.url] = _report_instant(item)
        report_at = instants[choice.chosen.url]
        if report_at is not None and report_at > moment.astimezone(timezone.utc):
            rejected.add(choice.chosen.url)
            resolutions[exact_url] = PostedChoice(
                kind="probe",
                exact=choice.exact,
                chosen=None,
                report_at=None,
                probe=choice.chosen,
            )
            continue
        accepted.add(choice.chosen.url)
    return rejected - accepted


def _cache_only(*, dry_run: bool, no_fetch: bool, fetch: bool) -> bool:
    """True when this call must not open the CDN.

    A real run with ``--no-fetch`` is cache only. ``--dry-run`` is cache
    only unless ``--fetch`` is also set.
    """
    return no_fetch or (dry_run and not fetch)


async def run_injury_season(
    conn: asyncpg.Connection,
    *,
    season: int,
    store: LocalInjuryReportStore,
    clock: Clock,
    client: httpx.AsyncClient | None,
    dry_run: bool,
    no_fetch: bool,
    restart: bool,
    fetch: bool = False,
    league: str = "nba",
    catalog: PlayerCatalog | None = None,
    catalog_loaded: bool = False,
) -> SeasonCoverage:
    """Fetch, parse, and record one season of T-time reports.

    ``run_injury_season`` loads the games, skips dates that already have
    a non-empty done file, and passes the remaining exact T URLs to
    ``fetch_urls`` in one call. A stored exact file is unchanged. A
    recorded 403 is handed to ``resolve_posted_report``, which fetches
    earlier slots inside 24 hours until it finds a PDF or runs out of
    slots. ``no_fetch``, and ``dry_run`` without ``fetch``, skip the
    CDN and read the cache, including a fallback PDF already stored.
    ``dry_run`` parses through ``ingest_report`` and does not mark a
    date done. A paused fetch marks only the dates whose slots all
    settled before the pause. A 403 whose fallback walk did not finish
    is not settled.

    Args:
        conn: An open connection.
        season: Start year.
        store: The gitignored PDF cache. Markers live under it.
        clock: Sleep and timestamps. Tests pass ``FakeClock``.
        client: HTTP client. Required when this call talks to the CDN.
        dry_run: Parse only. Write no rows and no marker.
        no_fetch: Do not call ``fetch_urls``.
        restart: Delete this season's markers before the walk. PDFs stay.
        fetch: With ``dry_run``, download missing T files. Ignored otherwise.
        league: ``nba``.
        catalog: Players for every report in this season. ``None`` loads
            one catalog here unless ``catalog_loaded`` is true. A backfill
            run passes the catalog it already loaded so the seasons do not
            each query ``players``.
        catalog_loaded: True when the caller already tried to load,
            including a failed load. A failed load passes ``catalog=None``
            and this flag, and the season ingests without matching.

    Returns:
        The season coverage. ``paused`` means the caller should stop.
    """
    if catalog is None and not catalog_loaded:
        try:
            catalog = await catalog_from_database(conn, league)
        except asyncpg.PostgresError as exc:
            logger.warning(
                "injury report catalog unavailable (%s)",
                type(exc).__name__,
            )
            catalog = None
    if restart:
        _reset_season(store.root, season)
    games = await load_games(conn, season, league=league)
    plans = plan_dates(games)
    done = {
        plan.game_date
        for plan in plans
        if _is_done(store.root, season, plan.game_date)
    }
    pending = [plan for plan in plans if plan.game_date not in done]
    cache_only = _cache_only(dry_run=dry_run, no_fetch=no_fetch, fetch=fetch)
    ordered = [] if cache_only else _urls_for(pending)

    moments = _decision_moments(games)
    resolutions: dict[str, PostedChoice] = {}
    by_url: dict[str, FetchResult] = {}
    requests_made = 0
    paused = False
    pause_blocks_run = True
    pause_reason: str | None = None
    probe_urls: tuple[str, ...] = ()
    limiter = RateLimiter(clock)

    if cache_only:
        for plan in plans:
            for slot in plan.slots:
                _load_cached_slot(moments[slot.url], slot, store, by_url, resolutions)
    else:
        for plan in plans:
            if plan.game_date not in done:
                continue
            for slot in plan.slots:
                _load_cached_slot(moments[slot.url], slot, store, by_url, resolutions)
        if ordered:
            if client is None:
                raise RuntimeError("a client is required to fetch injury reports")
            fetched = await fetch_urls(
                ordered,
                store=store,
                clock=clock,
                client=client,
                recheck_missing=False,
                limiter=limiter,
            )
            requests_made = fetched.requests_made
            for item in fetched.results:
                by_url[item.url] = item
            if fetched.paused:
                paused = True
                if fetched.results:
                    pause_reason = _pause_reason(fetched.results[-1])
                else:
                    pause_reason = "fetcher paused"
                logger.warning("injury report backfill paused (%s)", pause_reason)
            else:
                extra, fill_paused, fill_reason, probe_urls = await _fill_missing_slots(
                    pending,
                    moments,
                    by_url,
                    resolutions,
                    store=store,
                    clock=clock,
                    client=client,
                    limiter=limiter,
                )
                requests_made += extra
                if fill_paused:
                    paused = True
                    # The exact-name batch finished. One bad fallback name
                    # must not stop later dates or later seasons.
                    pause_blocks_run = False
                    pause_reason = fill_reason

    counted: dict[str, _Counted] = {}
    ingest_calls = 0
    skip_urls = _drop_titles_after_t(moments, by_url, resolutions)
    for item in by_url.values():
        if isinstance(item, Missing):
            counted[item.url] = _Counted("missing", 0, 0, 0, False)
            continue
        if isinstance(item, Stored):
            if item.url in skip_urls:
                counted[item.url] = _Counted("failed", 0, 0, 0, False)
                continue
            counted[item.url] = await _count_stored(
                conn, item, dry_run=dry_run, catalog=catalog
            )
            ingest_calls += 1
            continue
        counted[item.url] = _Counted("failed", 0, 0, 0, False)

    if cache_only:
        for plan in plans:
            for slot in plan.slots:
                if _counted_url(slot.url, resolutions) not in counted and slot.url not in counted:
                    counted[slot.url] = _Counted("failed", 0, 0, 0, False)

    if not dry_run:
        for plan in pending:
            # An earlier date that did not finish must not hide a later
            # date that did. Skip the open date and keep going.
            if not _settled(plan, by_url, resolutions):
                continue
            found = missing = failed = 0
            for slot in plan.slots:
                kind = _slot_kind(slot.url, counted, resolutions)
                if kind == "found":
                    found += 1
                elif kind == "missing":
                    missing += 1
                elif kind == "failed":
                    failed += 1
            _mark_done(
                store.root,
                season,
                plan.game_date,
                games=len(plan.games),
                found=found,
                missing=missing,
                failed=failed,
                slots=plan.slots,
                resolutions=resolutions,
            )

    return _coverage(
        season,
        games,
        plans,
        counted,
        requests_made=requests_made,
        paused=paused,
        pause_reason=pause_reason,
        fetched_urls=tuple(ordered) + probe_urls,
        ingest_calls=ingest_calls,
        resolutions=resolutions,
        pause_blocks_run=pause_blocks_run,
    )


def _add_kind(kind: str, totals: list[int]) -> None:
    """Add one slot to found, missing, failed, not_attempted, in that order."""
    if kind == "found":
        totals[0] += 1
    elif kind == "missing":
        totals[1] += 1
    elif kind == "failed":
        totals[2] += 1
    else:
        totals[3] += 1


def _coverage(
    season: int,
    games: Sequence[GameTip],
    plans: Sequence[DatePlan],
    counted: dict[str, _Counted],
    *,
    requests_made: int,
    paused: bool,
    pause_reason: str | None,
    fetched_urls: tuple[str, ...],
    ingest_calls: int,
    resolutions: dict[str, PostedChoice] | None = None,
    pause_blocks_run: bool = True,
) -> SeasonCoverage:
    """Add each URL once into the season totals, and once into its date.

    A URL shared by two dates counts once in the season and once on each
    date line. ``rows_parsed`` follows that same rule.
    """
    seen: set[str] = set()
    seen_files: set[str] = set()
    choices = resolutions or {}
    rows_parsed = not_yet = rows_written = unchanged = 0
    season_totals = [0, 0, 0, 0]
    missing_dates: list[date] = []
    date_rows: list[DateCoverage] = []
    unique: list[str] = []

    for plan in plans:
        day_totals = [0, 0, 0, 0]
        day_rows = day_nys = 0
        day_missing = 0
        day_files: set[str] = set()
        for slot in plan.slots:
            file_url = _counted_url(slot.url, choices)
            item = counted.get(file_url)
            kind = "not_attempted" if item is None else item.kind
            _add_kind(kind, day_totals)
            if kind == "missing":
                day_missing += 1
            if slot.url not in seen:
                seen.add(slot.url)
                unique.append(slot.url)
                _add_kind(kind, season_totals)
            if item is not None and file_url not in seen_files:
                seen_files.add(file_url)
                rows_parsed += item.rows
                not_yet += item.not_yet_submitted
                rows_written += item.rows_written
                if item.unchanged:
                    unchanged += 1
            if item is not None and file_url not in day_files:
                day_files.add(file_url)
                day_rows += item.rows
                day_nys += item.not_yet_submitted
        if day_missing:
            missing_dates.append(plan.game_date)
        date_rows.append(
            DateCoverage(
                game_date=plan.game_date,
                games=len(plan.games),
                slots=len(plan.slots),
                found=day_totals[0],
                missing=day_totals[1],
                failed=day_totals[2],
                not_attempted=day_totals[3],
                rows_parsed=day_rows,
                not_yet_submitted=day_nys,
            )
        )

    return SeasonCoverage(
        season=season,
        games=len(games),
        distinct_slots=len(unique),
        found=season_totals[0],
        missing=season_totals[1],
        failed=season_totals[2],
        not_attempted=season_totals[3],
        rows_parsed=rows_parsed,
        not_yet_submitted=not_yet,
        rows_written=rows_written,
        match_rate=MATCH_RATE,
        missing_dates=tuple(missing_dates),
        dates=tuple(date_rows),
        requests_made=requests_made,
        paused=paused,
        pause_reason=pause_reason,
        fetched_urls=fetched_urls,
        ingest_calls=ingest_calls,
        unchanged=unchanged,
        pause_blocks_run=pause_blocks_run,
    )


async def run_injury_backfill(
    conn: asyncpg.Connection,
    *,
    seasons: Sequence[int],
    store: LocalInjuryReportStore,
    clock: Clock,
    client: httpx.AsyncClient | None,
    dry_run: bool,
    no_fetch: bool,
    restart: Collection[int],
    fetch: bool = False,
    league: str = "nba",
) -> list[SeasonCoverage]:
    """Walk seasons in order. A pause stops the later seasons.

    When one season made an HTTP call, ``run_injury_backfill`` waits
    ``MIN_GAP_SECONDS`` before the next season's first call. The wait
    uses ``clock`` and is never shorter than the fetcher's own gap.
    A cache-only call does not wait, because it does not call the CDN.
    If a season pauses, the seasons after it are not started and make
    no requests.

    Args:
        conn: An open connection.
        seasons: Start years, oldest first.
        store: Shared PDF cache.
        clock: Shared clock so the gap spans seasons.
        client: Shared client. None only when this call does not fetch.
        dry_run: Forwarded to each season.
        no_fetch: Forwarded to each season.
        restart: Seasons whose marker files are deleted first.
        fetch: With ``dry_run``, download missing T files.
        league: ``nba``.

    Returns:
        One coverage per season that started. A paused season is last.
    """
    reports: list[SeasonCoverage] = []
    previous_requests = 0
    cache_only = _cache_only(dry_run=dry_run, no_fetch=no_fetch, fetch=fetch)
    catalog_loaded = False
    try:
        catalog = await catalog_from_database(conn, league)
    except asyncpg.PostgresError as exc:
        logger.warning(
            "injury report catalog unavailable (%s)",
            type(exc).__name__,
        )
        catalog = None
        catalog_loaded = True
    for season in seasons:
        if previous_requests > 0 and not cache_only:
            await clock.sleep(MIN_GAP_SECONDS)
        report = await run_injury_season(
            conn,
            season=season,
            store=store,
            clock=clock,
            client=client,
            dry_run=dry_run,
            no_fetch=no_fetch,
            restart=season in restart,
            fetch=fetch,
            league=league,
            catalog=catalog,
            catalog_loaded=catalog_loaded,
        )
        reports.append(report)
        previous_requests = report.requests_made
        if report.paused and report.pause_blocks_run:
            break
    return reports
