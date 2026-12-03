"""SPO-160: backfill the T-time official injury report for each game.

PDFs in this file are drawn in memory. The player name is made up.
Nothing here calls NBA.com or BALLDONTLIE. Postgres is the scratch
database from DATABASE_URL (throwaway, port 5441 in this run).
"""

from __future__ import annotations

import io
import json
import logging
import os
import sys
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import httpx
import pytest
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.backfill import cli
from app.backfill.injury_reports import (
    MATCH_RATE,
    GameTip,
    format_coverage,
    injury_season_list,
    plan_dates,
    run_injury_backfill,
    run_injury_season,
)
from app.migrations.runner import upgrade
from app.services.injury_report_fetcher import FakeClock, fetch_urls
from app.services.injury_report_slots import slots_for_tips
from app.services.injury_report_store import LocalInjuryReportStore

TODAY = date(2026, 11, 29)
PLAYER = "Zzebrafi, Quinn"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "nba_injury_cdn"
DATE_X = 40
TIME_X = 140
MATCH_X = 250
TEAM_X = 370
PLAYER_X = 560
STATUS_X = 760
REASON_X = 900


def _pdf(title: str, *, not_yet: bool) -> bytes:
    """One synthetic report. ``title`` is the Eastern clock printed on the page."""
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(1100, 620))
    pdf.setProducer("iTextSharp 5.5.0")
    pdf.setFont("Helvetica", 8)
    pdf.drawString(40, 590, f"Injury Report: {title}")
    y = 550
    for x, label in (
        (DATE_X, "Game Date"),
        (TIME_X, "Game Time"),
        (MATCH_X, "Matchup"),
        (TEAM_X, "Team"),
        (PLAYER_X, "Player Name"),
        (STATUS_X, "Current Status"),
        (REASON_X, "Reason"),
    ):
        pdf.drawString(x, y, label)
    pdf.drawString(DATE_X, 500, "01/15/2024")
    pdf.drawString(TIME_X, 500, "07:00 (ET)")
    pdf.drawString(MATCH_X, 500, "BOS@NYK")
    pdf.drawString(TEAM_X, 500, "Boston Celtics")
    pdf.drawString(PLAYER_X, 500, PLAYER)
    pdf.drawString(STATUS_X, 500, "Out")
    pdf.drawString(REASON_X, 500, "Rest")
    if not_yet:
        pdf.drawString(DATE_X, 460, "01/16/2024")
        pdf.drawString(TIME_X, 460, "08:00 (ET)")
        pdf.drawString(MATCH_X, 460, "LAL@GSW")
        pdf.drawString(TEAM_X, 460, "Los Angeles Lakers")
        pdf.drawString(REASON_X, 460, "NOT YET SUBMITTED")
    pdf.save()
    return buffer.getvalue()


def _bad_pdf() -> bytes:
    """A PDF that is not an injury report. The fetcher can store it. The parser cannot."""
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(400, 400))
    pdf.drawString(40, 100, "this page has no injury table")
    pdf.save()
    return buffer.getvalue()


GOOD = _pdf("01/15/24 05:30 PM", not_yet=True)
OTHER = _pdf("01/16/24 06:30 PM", not_yet=False)
BAD = _bad_pdf()


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _cdn(meta_name: str, *, status: int | None = None) -> httpx.Response:
    """One CDN response from ``fixtures/nba_injury_cdn``.

    Headers and the body come from that directory. ``status`` replaces
    the recorded status when a test retries 429 or 5xx with the
    text/plain body.
    """
    meta = _load(meta_name)
    body_name = meta.get("body_file") or meta.get("replay_body")
    if not isinstance(body_name, str):
        raise AssertionError(f"{meta_name} has no body file")
    copied: dict[str, str] = {}
    for key, value in meta["headers"].items():
        copied[str(key)] = str(value)
    code = int(meta["status"] if status is None else status)
    body = (FIXTURES / body_name).read_bytes()
    return httpx.Response(code, headers=copied, content=body)


def _pdf_response(body: bytes) -> httpx.Response:
    """Recorded 200 headers, with a reportlab body in place of the stand-in bytes."""
    recorded = _cdn("existing.meta.json")
    return httpx.Response(recorded.status_code, headers=dict(recorded.headers), content=body)


class RecordingTransport(httpx.AsyncBaseTransport):
    """Records each URL at the fake clock's current time. The handler picks the response."""

    def __init__(self, handler, clock: FakeClock) -> None:
        self.handler = handler
        self.clock = clock
        self.times: list[float] = []
        self.urls: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.times.append(self.clock.monotonic())
        self.urls.append(str(request.url))
        response = self.handler(request)
        response.request = request
        return response


def _client(handler, clock: FakeClock) -> tuple[httpx.AsyncClient, RecordingTransport]:
    transport = RecordingTransport(handler, clock)
    return httpx.AsyncClient(transport=transport), transport


def _by_name(pdfs: dict[str, bytes]):
    """Map a filename to a reportlab PDF. Any other name is the recorded XML 403."""

    def handler(request: httpx.Request) -> httpx.Response:
        name = str(request.url).rsplit("/", 1)[-1]
        body = pdfs.get(name)
        if body is None:
            return _cdn("missing.meta.json")
        return _pdf_response(body)

    return handler


def test_cdn_responses_come_from_fixtures() -> None:
    """This module does not type a CDN status, header map, or body inline."""
    source = Path(__file__).read_text(encoding="utf-8")
    for needle in (
        "headers" + "={",
        "headers " + "= {",
        "content=" + "b" + '"',
        "content=" + "b" + "'",
        '{"' + "Content-Type" + '"',
        "XML_" + "403",
        "Access" + "Denied",
        "application/" + "xml",
        "slow " + "down",
    ):
        assert needle not in source, needle


async def _prepare(conn: asyncpg.Connection, games: list[tuple]) -> None:
    """Apply migrations and insert synthetic games. ``games`` rows are not from a real feed."""
    await upgrade(conn)
    seasons = sorted({row[1] for row in games})
    for year in seasons:
        label = f"{year}-{(year + 1) % 100:02d}"
        await conn.execute(
            """
            INSERT INTO seasons (league, season_start_year, label)
            VALUES ('nba', $1, $2)
            ON CONFLICT (league, season_start_year) DO NOTHING
            """,
            year,
            label,
        )
    for game_id, season, game_date, tip, postponed in games:
        await conn.execute(
            """
            INSERT INTO games (
                league, bdl_game_id, season, date, datetime_utc, season_type, postponed
            )
            VALUES ('nba', $1, $2, $3, $4, 'regular_season', $5)
            """,
            game_id,
            season,
            game_date,
            tip,
            postponed,
        )


async def _counts(conn: asyncpg.Connection) -> tuple[int, int]:
    rows = await conn.fetchval("SELECT count(*) FROM nba_injury_report_rows")
    refreshes = await conn.fetchval("SELECT count(*) FROM source_refreshes")
    return int(rows), int(refreshes)


def _store(tmp_path: Path) -> LocalInjuryReportStore:
    return LocalInjuryReportStore(tmp_path / "pdfs")


def _done_files(store: LocalInjuryReportStore) -> list[Path]:
    root = store.root / "_checkpoints"
    if not root.is_dir():
        return []
    return sorted(root.rglob("*.done"))


def _with_database(url: str, database: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, f"/{database}", parts.query, parts.fragment))


# Tips chosen so two games share a T slot and one postponed game would add another URL.
TIP_A = datetime(2024, 11, 15, 0, 0, tzinfo=UTC)
TIP_B = datetime(2024, 11, 16, 0, 0, tzinfo=UTC)
TIP_C = datetime(2024, 11, 17, 1, 30, tzinfo=UTC)
TIP_SKIP = datetime(2024, 11, 18, 0, 0, tzinfo=UTC)
TIP_LATER = datetime(2025, 12, 24, 0, 0, tzinfo=UTC)


def _mix_games() -> list[tuple]:
    return [
        (1, 2024, date(2024, 11, 14), TIP_A, False),
        (2, 2024, date(2024, 11, 14), TIP_A, False),
        (3, 2024, date(2024, 11, 15), TIP_B, False),
        (4, 2024, date(2024, 11, 16), TIP_C, False),
        (5, 2024, date(2024, 11, 17), TIP_SKIP, True),
        (6, 2024, date(2024, 11, 18), None, False),
    ]


def _expected_urls(tips: list[datetime]) -> set[str]:
    return {slot.url for slot in slots_for_tips(tips)}


def _filename(url: str) -> str:
    return url.rsplit("/", 1)[-1]


# ---------------------------------------------------------------------------
# Season flags and the slot plan (no database)
# ---------------------------------------------------------------------------


def test_default_seasons_are_2024_and_2025() -> None:
    """No flags means the two seasons named in the ticket, not a hard-coded loop."""
    assert injury_season_list(None, [], []) == [2024, 2025]
    assert injury_season_list(["2024-25", "2025-26"], [], []) == [2024, 2025]
    assert injury_season_list([], [], [2024]) == [2024]
    assert injury_season_list(["2020-21"], [], []) == [2020]
    with pytest.raises(ValueError):
        injury_season_list(["2019-20"], [], [])


def test_plan_keeps_one_slot_per_shared_tip() -> None:
    """Two games at one tip are one file. The slot is T, from slots_for_tips."""
    games = [
        GameTip(1, 2024, date(2024, 11, 14), TIP_A),
        GameTip(2, 2024, date(2024, 11, 14), TIP_A),
        GameTip(3, 2024, date(2024, 11, 15), TIP_B),
    ]
    plans = plan_dates(games)
    assert [plan.game_date for plan in plans] == [date(2024, 11, 14), date(2024, 11, 15)]
    assert len(plans[0].slots) == 1
    assert plans[0].slots[0].url == slots_for_tips([TIP_A])[0].url
    assert {slot.url for plan in plans for slot in plan.slots} == _expected_urls([TIP_A, TIP_B])


# ---------------------------------------------------------------------------
# Fetch, write, resume
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_only_decision_time_urls_are_requested(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """The HTTP set is the T slots of the games that count. Postponed and null tips are absent."""
    await _prepare(scratch_conn, _mix_games())
    tips = [TIP_A, TIP_B, TIP_C]
    expected = _expected_urls(tips)
    assert len(expected) == 3
    skipped = _expected_urls([TIP_SKIP])
    assert skipped.isdisjoint(expected)

    bodies = {_filename(url): GOOD for url in expected}
    clock = FakeClock()
    client, transport = _client(_by_name(bodies), clock)
    report = await run_injury_season(
        scratch_conn,
        season=2024,
        store=_store(tmp_path),
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=False,
    )
    assert set(transport.urls) == expected
    assert len(transport.urls) == len(expected)
    assert skipped.isdisjoint(transport.urls)
    neighbor = next(iter(expected)).replace(".pdf", "_15.pdf")
    assert neighbor not in transport.urls
    assert report.distinct_slots == 3
    assert report.games == 4


@pytest.mark.asyncio
async def test_request_gap_is_at_least_one_second_across_the_run(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """Two seasons, two files. Every pair of HTTP calls is at least one second apart."""
    games = [
        (1, 2024, date(2024, 11, 14), TIP_A, False),
        (2, 2025, date(2025, 12, 23), TIP_LATER, False),
    ]
    await _prepare(scratch_conn, games)
    expected = _expected_urls([TIP_A, TIP_LATER])
    assert len(expected) == 2
    clock = FakeClock()
    client, transport = _client(
        _by_name({_filename(url): GOOD for url in expected}),
        clock,
    )
    await run_injury_backfill(
        scratch_conn,
        seasons=[2024, 2025],
        store=_store(tmp_path),
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=frozenset(),
    )
    gaps = [later - earlier for earlier, later in zip(transport.times, transport.times[1:])]
    assert len(transport.urls) == 2
    assert gaps
    assert all(gap >= 1.0 for gap in gaps)
    assert all(delay >= 1.0 for delay in clock.sleeps)


@pytest.mark.asyncio
async def test_coverage_counts_found_missing_bad_pdf_and_not_yet_submitted(
    scratch_conn: asyncpg.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """One stored report, one 403, one PDF that will not parse, and one NOT YET SUBMITTED row."""
    await _prepare(scratch_conn, _mix_games())
    found_name = slots_for_tips([TIP_A])[0].filename
    missing_name = slots_for_tips([TIP_B])[0].filename
    failed_name = slots_for_tips([TIP_C])[0].filename
    bodies = {
        found_name: GOOD,
        failed_name: BAD,
    }
    assert missing_name not in bodies
    clock = FakeClock()
    client, _transport = _client(_by_name(bodies), clock)
    caplog.set_level(logging.DEBUG, logger="app.backfill")
    caplog.set_level(logging.DEBUG, logger="app.services.injury_report_ingest")
    report = await run_injury_season(
        scratch_conn,
        season=2024,
        store=_store(tmp_path),
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=False,
    )
    text = format_coverage(report)
    assert report.games == 4
    assert report.distinct_slots == 3
    assert report.found == 1
    assert report.missing == 1
    assert report.failed == 1
    assert report.not_attempted == 0
    assert report.rows_parsed == 2
    assert report.not_yet_submitted == 1
    assert report.rows_written == 2
    assert report.match_rate == MATCH_RATE == "wired"
    assert report.missing_dates == (date(2024, 11, 15),)
    assert "match_rate=wired" in text
    assert "missing_dates=2024-11-15" in text
    assert PLAYER.split(",")[0] not in text
    assert PLAYER.split(",")[0] not in caplog.text
    assert await scratch_conn.fetchval(
        "SELECT count(*) FROM nba_injury_report_rows WHERE not_yet_submitted"
    ) == 1


@pytest.mark.asyncio
async def test_rerun_writes_zero_rows_and_makes_zero_requests(
    scratch_conn: asyncpg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second run ingests again. The unchanged row is the upsert, and the cache is not requested."""
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 14), TIP_A, False)])
    url = slots_for_tips([TIP_A])[0]
    clock = FakeClock()
    client, transport = _client(_by_name({url.filename: GOOD}), clock)
    store = _store(tmp_path)
    first = await run_injury_season(
        scratch_conn, season=2024, store=store, clock=clock, client=client,
        dry_run=False, no_fetch=False, restart=False,
    )
    count_after_first = await _counts(scratch_conn)
    assert first.rows_written == 2
    assert count_after_first[0] == 2
    assert transport.urls == [url.url]

    calls: list[list[str]] = []
    real = fetch_urls

    async def spy(urls: list[str], **kwargs: object) -> object:
        calls.append(list(urls))
        return await real(urls, **kwargs)

    monkeypatch.setattr("app.backfill.injury_reports.fetch_urls", spy)
    second = await run_injury_season(
        scratch_conn, season=2024, store=store, clock=clock, client=client,
        dry_run=False, no_fetch=False, restart=False,
    )
    assert second.requests_made == 0
    assert second.rows_written == 0
    assert second.ingest_calls > 0
    assert second.unchanged == second.ingest_calls
    assert await _counts(scratch_conn) == count_after_first
    assert calls == []


@pytest.mark.asyncio
async def test_resume_skips_done_dates(
    scratch_conn: asyncpg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 429 stops the second date. The next run does not hand the finished date to fetch_urls."""
    await _prepare(
        scratch_conn,
        [
            (1, 2024, date(2024, 11, 14), TIP_A, False),
            (2, 2024, date(2024, 11, 15), TIP_B, False),
            (3, 2024, date(2024, 11, 16), TIP_C, False),
        ],
    )
    urls = slots_for_tips([TIP_A, TIP_B, TIP_C])
    first_name = slots_for_tips([TIP_A])[0].filename
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        name = str(request.url).rsplit("/", 1)[-1]
        if name == first_name:
            return _pdf_response(GOOD)
        return _cdn("text_plain.meta.json", status=429)

    client, transport = _client(handler, clock)
    store = _store(tmp_path)
    first = await run_injury_season(
        scratch_conn, season=2024, store=store, clock=clock, client=client,
        dry_run=False, no_fetch=False, restart=False,
    )
    assert first.paused
    done = {path.name for path in _done_files(store)}
    assert "2024-11-14.done" in done
    assert "2024-11-15.done" not in done
    assert "2024-11-16.done" not in done

    calls: list[list[str]] = []
    real = fetch_urls

    async def spy(urls: list[str], **kwargs: object) -> object:
        calls.append(list(urls))
        return await real(urls, **kwargs)

    monkeypatch.setattr("app.backfill.injury_reports.fetch_urls", spy)
    clock2 = FakeClock()
    client2, transport2 = _client(
        _by_name({slot.filename: OTHER for slot in urls}),
        clock2,
    )
    second = await run_injury_season(
        scratch_conn, season=2024, store=store, clock=clock2, client=client2,
        dry_run=False, no_fetch=False, restart=False,
    )
    assert calls
    handed = [url for batch in calls for url in batch]
    assert slots_for_tips([TIP_A])[0].url not in handed
    assert slots_for_tips([TIP_A])[0].url not in transport2.urls
    assert second.paused is False
    assert "2024-11-15.done" in {path.name for path in _done_files(store)}


@pytest.mark.asyncio
async def test_dry_run_writes_zero_rows_and_prints_coverage(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """Dry-run alone does not call the CDN and does not change the cache."""
    await _prepare(scratch_conn, _mix_games())
    before = await _counts(scratch_conn)
    clock = FakeClock()
    client, transport = _client(_by_name({}), clock)
    store = _store(tmp_path)
    store.root.mkdir()
    sentinel = store.root / "keep.txt"
    sentinel.write_text("same\n", encoding="utf-8")
    snapshot = {
        path.relative_to(store.root): path.read_bytes()
        for path in store.root.rglob("*")
        if path.is_file()
    }
    report = await run_injury_season(
        scratch_conn, season=2024, store=store, clock=clock, client=client,
        dry_run=True, no_fetch=False, restart=False,
    )
    text = format_coverage(report)
    after = {
        path.relative_to(store.root): path.read_bytes()
        for path in store.root.rglob("*")
        if path.is_file()
    }
    assert await _counts(scratch_conn) == before == (0, 0)
    assert report.rows_written == 0
    assert report.rows_parsed == 0
    assert report.requests_made == 0
    assert "match_rate=wired" in text
    assert transport.urls == []
    assert _done_files(store) == []
    assert snapshot == after


@pytest.mark.asyncio
async def test_no_fetch_makes_zero_requests(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """Cache-only reads files that are already stored and does not call the CDN."""
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 14), TIP_A, False)])
    url = slots_for_tips([TIP_A])[0]
    clock = FakeClock()
    client, transport = _client(_by_name({url.filename: GOOD}), clock)
    store = _store(tmp_path)
    await run_injury_season(
        scratch_conn, season=2024, store=store, clock=clock, client=client,
        dry_run=True, no_fetch=False, fetch=True, restart=False,
    )
    assert transport.urls == [url.url]
    clock2 = FakeClock()
    client2, transport2 = _client(_by_name({}), clock2)
    cached = await run_injury_season(
        scratch_conn, season=2024, store=store, clock=clock2, client=client2,
        dry_run=True, no_fetch=True, restart=False,
    )
    assert transport2.urls == []
    assert cached.requests_made == 0
    assert cached.found == 1
    assert cached.rows_parsed == 2
    empty = LocalInjuryReportStore(tmp_path / "empty")
    clock3 = FakeClock()
    client3, transport3 = _client(_by_name({}), clock3)
    missed = await run_injury_season(
        scratch_conn, season=2024, store=empty, clock=clock3, client=client3,
        dry_run=True, no_fetch=True, restart=False,
    )
    assert transport3.urls == []
    assert missed.requests_made == 0
    assert missed.found == 0
    assert missed.failed == 1


@pytest.mark.asyncio
async def test_block_pauses_and_does_not_speed_up(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """Five 429s pause the run. Later files are not requested. Waits never get shorter."""
    await _prepare(
        scratch_conn,
        [
            (1, 2024, date(2024, 11, 14), TIP_A, False),
            (2, 2024, date(2024, 11, 15), TIP_B, False),
        ],
    )
    first = slots_for_tips([TIP_A])[0].url
    second = slots_for_tips([TIP_B])[0].url
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        return _cdn("text_plain.meta.json", status=429)

    client, transport = _client(handler, clock)
    report = await run_injury_season(
        scratch_conn, season=2024, store=_store(tmp_path), clock=clock, client=client,
        dry_run=False, no_fetch=False, restart=False,
    )
    text = format_coverage(report)
    assert report.paused
    assert "paused:" in text
    assert "later dates were not requested" in text
    assert transport.urls == [first] * 5
    assert second not in transport.urls
    assert clock.sleeps
    assert all(delay >= 1.0 for delay in clock.sleeps)
    assert clock.sleeps == sorted(clock.sleeps)
    assert _done_files(_store(tmp_path)) == []


@pytest.mark.asyncio
async def test_catalog_is_passed(
    scratch_conn: asyncpg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One season builds one catalog and passes that same object on every ingest."""
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 14), TIP_A, False)])
    url = slots_for_tips([TIP_A])[0]
    seen: list[object] = []
    from app.services.injury_report_ingest import ingest_report as real

    async def spy(conn: asyncpg.Connection, stored: object, **kwargs: object) -> object:
        seen.append(kwargs.get("catalog"))
        return await real(conn, stored, **kwargs)

    monkeypatch.setattr("app.backfill.injury_reports.ingest_report", spy)
    clock = FakeClock()
    client, _transport = _client(_by_name({url.filename: GOOD}), clock)
    await run_injury_season(
        scratch_conn, season=2024, store=_store(tmp_path), clock=clock, client=client,
        dry_run=False, no_fetch=False, restart=False,
    )
    assert seen
    assert all(item is not None and item is seen[0] for item in seen)


@pytest.mark.asyncio
async def test_restart_walks_dates_again_without_new_http(
    scratch_conn: asyncpg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--restart-season clears the done files. Stored PDFs are still not downloaded again."""
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 14), TIP_A, False)])
    url = slots_for_tips([TIP_A])[0]
    clock = FakeClock()
    client, transport = _client(_by_name({url.filename: GOOD}), clock)
    store = _store(tmp_path)
    await run_injury_season(
        scratch_conn, season=2024, store=store, clock=clock, client=client,
        dry_run=False, no_fetch=False, restart=False,
    )
    assert _done_files(store)

    calls: list[list[str]] = []
    real = fetch_urls

    async def spy(urls: list[str], **kwargs: object) -> object:
        calls.append(list(urls))
        return await real(urls, **kwargs)

    monkeypatch.setattr("app.backfill.injury_reports.fetch_urls", spy)
    report = await run_injury_season(
        scratch_conn, season=2024, store=store, clock=clock, client=client,
        dry_run=False, no_fetch=False, restart=True,
    )
    assert calls == [[url.url]]
    assert report.requests_made == 0
    assert transport.urls == [url.url]
    assert report.rows_written == 0


def test_scheduler_and_fetch_flag_stay_unchanged() -> None:
    """This command is not registered on the scheduler, and the flag still defaults to off."""
    import inspect

    import app.services.scheduler as scheduler
    from app.settings import Settings

    source = inspect.getsource(scheduler)
    assert "injury_reports" not in source
    assert "run_injury_backfill" not in source
    assert Settings.model_fields["injury_pdf_fetch_enabled"].default is False


def test_cli_does_not_print_the_dsn(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """A connection error that repeats the DSN must not show the password. No BDL key is required."""
    password = "pw-must-not-leak"
    dsn = f"postgresql://nba:{password}@127.0.0.1:1/nba_history"

    async def loud_connect(dsn: str, **kwargs: object) -> None:
        logging.getLogger("app.backfill.cli").warning("connecting with %s", dsn)
        raise RuntimeError(f"could not use {dsn}")

    monkeypatch.setattr(cli.asyncpg, "connect", loud_connect)
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.delenv("BALLDONTLIE_API_KEY", raising=False)
    caplog.set_level(logging.DEBUG)
    code = cli.main(
        ["--data", "injury_reports", "--season", "2024", "--no-fetch", "--verbose"],
        today=TODAY,
    )
    text = caplog.text + capsys.readouterr().out + capsys.readouterr().err
    assert code == 1
    assert password not in text
    assert dsn not in text


def test_cli_twice_prints_coverage_and_writes_zero_on_the_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The CLI entry, twice, against a throwaway database and a fake CDN."""
    import asyncio

    admin = os.environ["DATABASE_URL"]
    name = f"spo160_{uuid.uuid4().hex[:8]}"

    async def _create() -> str:
        conn = await asyncpg.connect(admin)
        await conn.execute(f'CREATE DATABASE "{name}"')
        await conn.close()
        return _with_database(admin, name)

    dsn = asyncio.run(_create())
    monkeypatch.setenv("SPO160_DSN", dsn)
    try:
        async def _seed() -> None:
            conn = await asyncpg.connect(dsn)
            await _prepare(conn, [(1, 2024, date(2024, 11, 14), TIP_A, False)])
            await conn.close()

        asyncio.run(_seed())
        url = slots_for_tips([TIP_A])[0]
        clock = FakeClock()
        client, transport = _client(_by_name({url.filename: GOOD}), clock)
        args = [
            "--data", "injury_reports", "--season", "2024",
            "--dsn-env", "SPO160_DSN", "--pdf-dir", str(tmp_path / "pdfs"),
        ]
        first_code = cli.main(args, today=TODAY, client=client, clock=clock)
        first_text = capsys.readouterr().out
        second_code = cli.main(args, today=TODAY, client=client, clock=clock)
        second_text = capsys.readouterr().out
        report_path = Path("/tmp/spo160-coverage.txt")
        report_path.write_text(first_text + "\n---\n" + second_text, encoding="utf-8")
        assert first_code == 0
        assert second_code == 0
        assert "rows_written=2" in first_text
        assert "requests=1" in first_text
        assert "rows_written=0" in second_text
        assert "requests=0" in second_text
        assert "match_rate=wired" in first_text
        assert "match_rate=wired" in second_text
        assert PLAYER.split(",")[0] not in first_text + second_text
        assert len(transport.urls) == 1
    finally:
        async def _drop() -> None:
            conn = await asyncpg.connect(admin)
            await conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
            await conn.close()

        asyncio.run(_drop())


@pytest.mark.asyncio
async def test_dry_run_fetch_requests_only_the_decision_time_urls(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """--dry-run --fetch downloads the T files and writes no rows, refreshes, or markers."""
    await _prepare(scratch_conn, _mix_games())
    before = await _counts(scratch_conn)
    tips = [TIP_A, TIP_B, TIP_C]
    expected = _expected_urls(tips)
    bodies = {_filename(url): GOOD for url in expected}
    clock = FakeClock()
    client, transport = _client(_by_name(bodies), clock)
    store = _store(tmp_path)
    report = await run_injury_season(
        scratch_conn, season=2024, store=store, clock=clock, client=client,
        dry_run=True, no_fetch=False, fetch=True, restart=False,
    )
    assert set(transport.urls) == expected
    assert len(transport.urls) == len(expected)
    assert report.rows_written == 0
    assert report.rows_parsed == 6
    assert await _counts(scratch_conn) == before == (0, 0)
    assert _done_files(store) == []
    assert list(store.root.rglob("*.pdf"))


@pytest.mark.asyncio
async def test_pause_in_the_first_season_makes_no_requests_in_the_second(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """A pause while season 2024 is fetching does not start season 2025."""
    await _prepare(
        scratch_conn,
        [
            (1, 2024, date(2024, 11, 14), TIP_A, False),
            (2, 2025, date(2025, 12, 23), TIP_LATER, False),
        ],
    )
    later = slots_for_tips([TIP_LATER])[0].url
    clock = FakeClock()
    client, transport = _client(lambda _request: _cdn("html_403.meta.json"), clock)
    reports = await run_injury_backfill(
        scratch_conn,
        seasons=[2024, 2025],
        store=_store(tmp_path),
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=frozenset(),
    )
    assert len(reports) == 1
    assert reports[0].season == 2024
    assert reports[0].paused is True
    assert transport.urls
    assert later not in transport.urls


@pytest.mark.asyncio
async def test_done_marker_payload_is_non_empty_and_has_no_player_name(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """A finished date leaves a non-empty marker of counts, published by os.replace."""
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 14), TIP_A, False)])
    url = slots_for_tips([TIP_A])[0]
    clock = FakeClock()
    client, _transport = _client(_by_name({url.filename: GOOD}), clock)
    store = _store(tmp_path)
    await run_injury_season(
        scratch_conn, season=2024, store=store, clock=clock, client=client,
        dry_run=False, no_fetch=False, restart=False,
    )
    markers = _done_files(store)
    assert [path.name for path in markers] == ["2024-11-14.done"]
    payload = markers[0].read_text(encoding="utf-8")
    assert payload.strip()
    assert "season=2024" in payload
    assert "date=2024-11-14" in payload
    assert "games=1" in payload
    assert PLAYER not in payload
    assert not list(markers[0].parent.glob("*.partial"))


def test_unreadable_done_marker_is_not_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zero-byte marker is not done, and neither is one that cannot be read."""
    from app.backfill.injury_reports import _done_path, _is_done

    day = date(2024, 11, 14)
    path = _done_path(tmp_path, 2024, day)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"")
    assert _is_done(tmp_path, 2024, day) is False
    path.write_bytes(b"season=2024\ndate=2024-11-14\n")
    assert _is_done(tmp_path, 2024, day) is True

    def unreadable(self: Path) -> bytes:
        raise OSError("unreadable")

    monkeypatch.setattr(Path, "read_bytes", unreadable)
    assert _is_done(tmp_path, 2024, day) is False


def test_cli_rejects_contradictory_fetch_flags(capsys: pytest.CaptureFixture[str]) -> None:
    """--fetch without --dry-run, and --fetch with --no-fetch, exit non-zero."""
    with pytest.raises(SystemExit) as caught:
        cli.main(["--data", "injury_reports", "--fetch", "--season", "2024"], today=TODAY)
    assert caught.value.code not in (0, None)
    assert "--fetch is only allowed with --dry-run" in capsys.readouterr().err

    with pytest.raises(SystemExit) as caught:
        cli.main(
            [
                "--data", "injury_reports", "--dry-run", "--fetch", "--no-fetch",
                "--season", "2024",
            ],
            today=TODAY,
        )
    assert caught.value.code not in (0, None)
    assert "--fetch cannot be combined with --no-fetch" in capsys.readouterr().err


def test_cli_dry_run_alone_does_not_fetch_and_dry_run_fetch_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command wires --dry-run to zero requests and --dry-run --fetch to the T URL."""
    import asyncio

    admin = os.environ["DATABASE_URL"]
    name = f"spo160_{uuid.uuid4().hex[:8]}"

    async def _create() -> str:
        conn = await asyncpg.connect(admin)
        await conn.execute(f'CREATE DATABASE "{name}"')
        await conn.close()
        return _with_database(admin, name)

    dsn = asyncio.run(_create())
    monkeypatch.setenv("SPO160_DSN", dsn)
    try:
        async def _seed() -> None:
            conn = await asyncpg.connect(dsn)
            await _prepare(conn, [(1, 2024, date(2024, 11, 14), TIP_A, False)])
            await conn.close()

        asyncio.run(_seed())
        pdf_dir = tmp_path / "pdfs"
        pdf_dir.mkdir()
        keep = pdf_dir / "keep.txt"
        keep.write_text("same\n", encoding="utf-8")
        snapshot = {keep.name: keep.read_bytes()}

        def opened(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("dry-run opened the CDN")

        monkeypatch.setattr("app.services.injury_report_fetcher.build_client", opened)
        quiet = cli.main(
            [
                "--data", "injury_reports", "--season", "2024", "--dry-run",
                "--dsn-env", "SPO160_DSN", "--pdf-dir", str(pdf_dir),
            ],
            today=TODAY,
        )
        assert quiet == 0
        assert {path.name: path.read_bytes() for path in pdf_dir.rglob("*") if path.is_file()} == snapshot

        url = slots_for_tips([TIP_A])[0]
        clock = FakeClock()
        client, transport = _client(_by_name({url.filename: GOOD}), clock)
        fetched = cli.main(
            [
                "--data", "injury_reports", "--season", "2024", "--dry-run", "--fetch",
                "--dsn-env", "SPO160_DSN", "--pdf-dir", str(pdf_dir),
            ],
            today=TODAY,
            client=client,
            clock=clock,
        )
        text = capsys.readouterr().out
        assert fetched == 0
        assert transport.urls == [url.url]
        assert "rows_written=0" in text
        assert _done_files(LocalInjuryReportStore(pdf_dir)) == []

        async def _still_empty() -> tuple[int, int]:
            conn = await asyncpg.connect(dsn)
            counts = await _counts(conn)
            await conn.close()
            return counts

        assert asyncio.run(_still_empty()) == (0, 0)
    finally:
        async def _drop() -> None:
            conn = await asyncpg.connect(admin)
            await conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
            await conn.close()

        asyncio.run(_drop())
