"""SPO-152: monitor official injury-report fetch, parse, and coverage.

PDFs are drawn in memory. Names and clubs are made up, the same way the
SPO-150 and SPO-157 tests draw them. Nothing here reads an official report
or calls the NBA CDN.
"""

from __future__ import annotations

import io
import json
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import asyncpg
import httpx
import pytest
import pytest_asyncio
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.api.health import get_scheduler_status, health_check
from app.migrations.runner import upgrade
from app.models.schemas import HealthResponse
from app.services.injury_report_fetcher import FakeClock, fetch_urls
from app.services.injury_report_ingest import ingest_report
from app.services.injury_report_monitor import (
    NYS_RATE_ALERT_THRESHOLD,
    PauseState,
    alert_high_nys_rate,
    alert_missing_slots,
    alert_missing_t_time_report,
    last_successful_official_refresh,
    note_nys_rate,
    observe_current_fetch,
    pause_after_failure,
    unmatched_name_rate_alert,
)
from app.services.injury_report_store import LocalInjuryReportStore
from app.services.injury_report_types import Blocked, Failed, RunReport
from app.settings import Settings

MONITOR = "app.services.injury_report_monitor"
PLAYER = "Quinn, Zebra"
CLUB = "Example Owls"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "nba_injury_cdn"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _cdn(
    meta_name: str,
    *,
    status: int | None = None,
    header_overrides: dict[str, str] | None = None,
) -> httpx.Response:
    """Build one CDN response from ``fixtures/nba_injury_cdn``.

    Headers and the body come from that directory. ``status`` replaces
    the recorded status when a test retries 429 or 5xx with the
    text/plain body.
    """
    meta = _load(meta_name)
    body_name = meta.get("body_file") or meta.get("replay_body")
    if not isinstance(body_name, str):
        raise AssertionError(f"{meta_name} has no body file")
    headers = {str(key): str(value) for key, value in meta["headers"].items()}
    if header_overrides:
        headers.update(header_overrides)
    code = int(meta["status"] if status is None else status)
    body = (FIXTURES / body_name).read_bytes()
    return httpx.Response(code, headers=headers, content=body)


def test_cdn_responses_come_from_fixtures() -> None:
    """This module does not type a CDN status, header map, or body inline."""
    source = Path(__file__).read_text(encoding="utf-8")
    for needle in (
        "headers" + "={",
        "content=" + "b" + '"',
        "content=" + "b" + "'",
        '{"' + "Content-Type" + '"',
    ):
        assert needle not in source, needle


@pytest_asyncio.fixture
async def db(scratch_conn: asyncpg.Connection) -> asyncpg.Connection:
    applied = await upgrade(scratch_conn)
    assert applied[-1] == "007"
    return scratch_conn


def _blocked(reason: str = "403 body was html") -> RunReport:
    return RunReport(
        results=(
            Blocked(tag="blocked", url="https://cdn.example/report.pdf", reason=reason),
        ),
        paused=True,
        requests_made=1,
    )


def _failed(kind: str, status: int | None) -> RunReport:
    return RunReport(
        results=(
            Failed(
                tag="error",
                url="https://cdn.example/report.pdf",
                kind=kind,
                status=status,
            ),
        ),
        paused=True,
        requests_made=5,
    )


def _pdf(player: str = PLAYER, club: str = CLUB) -> bytes:
    """One synthetic report. The title minute is 5:30 PM Eastern on 2024-01-15."""
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(1100, 620))
    pdf.setProducer("iTextSharp 5.5.0")
    pdf.setFont("Helvetica", 8)
    pdf.drawString(40, 590, "Injury Report: 01/15/24 05:30 PM")
    for x, label in (
        (40, "Game Date"),
        (140, "Game Time"),
        (250, "Matchup"),
        (370, "Team"),
        (560, "Player Name"),
        (760, "Current Status"),
        (900, "Reason"),
    ):
        pdf.drawString(x, 550, label)
    for x, text in (
        (40, "01/15/2024"),
        (250, "OWL@FOX"),
        (370, club),
        (560, player),
        (760, "Out"),
        (900, "Rest"),
    ):
        pdf.drawString(x, 500, text)
    pdf.save()
    return buffer.getvalue()


class _Transport(httpx.AsyncBaseTransport):
    """Hands the handler's response back. Records the URL and does not sleep."""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.urls: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        response = self.handler(request)
        response.request = request
        return response


def _client(handler) -> tuple[httpx.AsyncClient, _Transport]:
    transport = _Transport(handler)
    return httpx.AsyncClient(transport=transport), transport


@pytest.mark.asyncio
async def test_failed_fetch_is_on_the_refresh_row(
    db: asyncpg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """HTTP, timeout, and a CDN block each land on their own refresh row."""
    moment = datetime(2026, 4, 2, 18, 0, tzinfo=UTC)
    cases = [
        (_blocked(), "fetch blocked: 403 body was html"),
        (_failed("http", 503), "fetch http 503"),
        (_failed("timeout", None), "fetch timeout"),
    ]
    clock = FakeClock(moment)
    with caplog.at_level(logging.ERROR, logger=MONITOR):
        for offset, (report, _text) in enumerate(cases):
            await observe_current_fetch(
                report,
                moment=moment + timedelta(minutes=15 * offset),
                game_day=True,
                clock=clock,
                pause=PauseState(),
                conn=db,
            )
    rows = await db.fetch(
        """
        SELECT complete, error
        FROM source_refreshes
        WHERE source = 'injuries_nba_official'
        ORDER BY refreshed_at
        """
    )
    assert [row["error"] for row in rows] == [text for _report, text in cases]
    assert [row["complete"] for row in rows] == [False, False, False]
    assert len(caplog.records) == 3
    assert all(record.levelno == logging.ERROR for record in caplog.records)
    logged = " ".join(record.message for record in caplog.records)
    assert "cdn.example" not in logged
    assert PLAYER not in logged


@pytest.mark.asyncio
async def test_failed_parse_is_on_the_refresh_row(
    db: asyncpg.Connection, tmp_path: Path
) -> None:
    """A PDF that will not parse stores complete false and an error."""
    store = LocalInjuryReportStore(tmp_path)
    broken_at = datetime(2024, 1, 15, 18, 30, tzinfo=UTC)
    store.put_pdf(
        "https://cdn.example/Injury-Report_2024-01-15_01PM.pdf",
        b"this is not a pdf",
        fetched_at=broken_at,
        last_modified_raw="Mon, 15 Jan 2024 18:30:00 GMT",
        last_modified_utc=broken_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    outcome = await ingest_report(db, store.iter_stored()[0])
    assert outcome.tag == "failed"
    assert outcome.error
    row = await db.fetchrow(
        """
        SELECT complete, error, rows_seen, rows_written
        FROM source_refreshes
        WHERE source = 'injuries_nba_official' AND refreshed_at = $1
        """,
        broken_at,
    )
    assert row["complete"] is False
    assert row["error"]
    assert row["rows_seen"] == 0
    assert row["rows_written"] == 0
    assert PLAYER not in row["error"]


@pytest.mark.asyncio
async def test_missing_t_time_report_logs_an_error(
    db: asyncpg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """After T, a slot with no complete row logs ERROR. Before T it does not."""
    tip = datetime(2026, 3, 1, 23, 0, tzinfo=UTC)
    before_t = tip - timedelta(hours=3, seconds=1)
    after_t = tip - timedelta(hours=2)
    with caplog.at_level(logging.ERROR, logger=MONITOR):
        quiet = await alert_missing_slots(db, now=before_t, tips=[tip])
        assert quiet == 0
        assert caplog.records == []
        missing = await alert_missing_slots(db, now=after_t, tips=[tip])
    assert missing == 1
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.ERROR
    assert "injury report missing at T" in caplog.records[0].message
    assert PLAYER not in caplog.records[0].message


@pytest.mark.asyncio
async def test_missing_t_error_is_only_inside_the_window(
    db: asyncpg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """ERROR while now is in [T, tip). Quiet at tip and after tip."""
    tip = datetime(2026, 3, 1, 23, 0, tzinfo=UTC)
    inside = tip - timedelta(hours=1)
    with caplog.at_level(logging.ERROR, logger=MONITOR):
        assert await alert_missing_slots(db, now=inside, tips=[tip]) == 1
        assert len(caplog.records) == 1
        assert caplog.records[0].levelno == logging.ERROR
        caplog.clear()
        assert await alert_missing_slots(db, now=tip, tips=[tip]) == 0
        assert await alert_missing_slots(
            db, now=tip + timedelta(minutes=30), tips=[tip]
        ) == 0
        alert_missing_t_time_report(now=tip, tip=tip, present=False)
        alert_missing_t_time_report(
            now=tip + timedelta(hours=2), tip=tip, present=False
        )
    assert caplog.records == []


@pytest.mark.asyncio
async def test_high_nys_rate_close_to_tip_logs_and_is_stored(
    db: asyncpg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """A rate at the threshold, inside the 3-hour window, logs WARNING."""
    report_at = datetime(2026, 3, 1, 21, 0, tzinfo=UTC)
    tip = datetime(2026, 3, 1, 23, 0, tzinfo=UTC)
    await db.execute(
        """
        INSERT INTO source_refreshes (
            league, source, refreshed_at, complete, rows_seen, rows_written
        ) VALUES ('nba', 'injuries_nba_official', $1, true, 2, 2)
        """,
        report_at,
    )
    await db.executemany(
        """
        INSERT INTO nba_injury_report_rows (
            league, report_at, game_date, matchup, team_name, player_raw,
            not_yet_submitted, all_players_available
        ) VALUES (
            'nba', $1, '2026-03-01', 'OWL@FOX', $2, '', true, false
        )
        """,
        [(report_at, CLUB), (report_at, "Sample Foxes")],
    )
    assert NYS_RATE_ALERT_THRESHOLD == 0.5
    with caplog.at_level(logging.WARNING, logger=MONITOR):
        rate = await note_nys_rate(
            db, report_at=report_at, now=report_at, tips=[tip]
        )
    assert rate == 1.0
    stored = await db.fetchval(
        """
        SELECT error FROM source_refreshes
        WHERE source = 'injuries_nba_official' AND refreshed_at = $1
        """,
        report_at,
    )
    assert stored == "not_yet_submitted_rate=1.00"
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "not_yet_submitted rate" in warnings[0].message
    logged = " ".join(record.message for record in caplog.records)
    assert PLAYER not in logged
    assert CLUB not in logged
    assert "Sample Foxes" not in logged


def test_nys_rate_outside_the_window_or_under_the_line_is_quiet(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tip = datetime(2026, 3, 1, 23, 0, tzinfo=UTC)
    at_t = tip - timedelta(hours=3)
    with caplog.at_level(logging.WARNING, logger=MONITOR):
        alert_high_nys_rate(now=at_t, tip=tip, rate=NYS_RATE_ALERT_THRESHOLD)
        assert any(record.levelno == logging.WARNING for record in caplog.records)
        caplog.clear()
        alert_high_nys_rate(
            now=at_t, tip=tip, rate=NYS_RATE_ALERT_THRESHOLD - 0.01
        )
        alert_high_nys_rate(
            now=tip - timedelta(hours=3, seconds=1), tip=tip, rate=1.0
        )
        alert_high_nys_rate(now=tip, tip=tip, rate=1.0)
        alert_high_nys_rate(now=tip - timedelta(hours=5), tip=tip, rate=1.0)
    assert caplog.records == []


@pytest.mark.asyncio
async def test_last_success_ignores_failed_refreshes(db: asyncpg.Connection) -> None:
    success_at = datetime(2026, 3, 1, 18, 0, tzinfo=UTC)
    failure_at = datetime(2026, 3, 1, 19, 0, tzinfo=UTC)
    assert await last_successful_official_refresh(db) is None
    await db.execute(
        """
        INSERT INTO source_refreshes (
            league, source, refreshed_at, complete, rows_seen, rows_written, error
        ) VALUES
            ('nba', 'injuries_nba_official', $1, true, 3, 3, NULL),
            ('nba', 'injuries_nba_official', $2, false, 0, 0, 'fetch timeout')
        """,
        success_at,
        failure_at,
    )
    found = await last_successful_official_refresh(db)
    assert found == success_at


@pytest.mark.asyncio
async def test_scheduler_status_exposes_a_timestamp_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The liveness probe stays three fields. The operator route gains a time."""
    health = await health_check()
    assert set(health.model_dump().keys()) == {"ok", "service", "time"}
    assert set(HealthResponse.model_fields) == {"ok", "service", "time"}

    idle = await get_scheduler_status()
    assert idle["injury_report_last_success"] is None

    async def reader() -> datetime:
        return datetime(2026, 3, 1, 18, 0, tzinfo=UTC)

    monkeypatch.setattr(
        "app.services.injury_report_monitor.read_last_successful_official_refresh",
        reader,
    )
    status = await get_scheduler_status()
    assert status["injury_report_last_success"] == "2026-03-01T18:00:00Z"
    assert PLAYER not in str(status)


@pytest.mark.asyncio
async def test_cdn_block_and_repeated_errors_increase_the_wait() -> None:
    """A block, then another block, sleeps 1s then 2s. Later URLs are not fetched."""
    clock = FakeClock(datetime(2026, 4, 2, tzinfo=UTC))
    urls = [
        "https://cdn.example/Injury-Report_2024-11-14_01PM.pdf",
        "https://cdn.example/Injury-Report_2024-11-14_02PM.pdf",
    ]

    def block(_request: httpx.Request) -> httpx.Response:
        return _cdn("html_403.meta.json")

    client, transport = _client(block)

    with TemporaryDirectory() as directory:
        store = LocalInjuryReportStore(Path(directory))
        report = await fetch_urls(urls, store=store, clock=clock, client=client)
    await client.aclose()
    assert report.paused is True
    assert transport.urls == [urls[0]]
    state = PauseState()
    state = await pause_after_failure(clock, state, report)
    state = await pause_after_failure(clock, state, report)
    assert clock.sleeps == [1.0, 2.0]
    assert all(delay >= 1.0 for delay in clock.sleeps)
    assert clock.sleeps[1] > clock.sleeps[0]

    retry_clock = FakeClock()

    def busy(_request: httpx.Request) -> httpx.Response:
        return _cdn("text_plain.meta.json", status=429)

    retry_client, retry_transport = _client(busy)
    with TemporaryDirectory() as directory:
        retry_store = LocalInjuryReportStore(Path(directory))
        retried = await fetch_urls(
            ["https://cdn.example/Injury-Report_2024-11-14_03PM.pdf"],
            store=retry_store,
            clock=retry_clock,
            client=retry_client,
        )
    await retry_client.aclose()
    assert retried.paused is True
    assert len(retry_transport.urls) == 5
    assert retry_clock.sleeps == [1.0, 2.0, 4.0, 8.0]
    assert all(later >= earlier for earlier, later in zip(retry_clock.sleeps, retry_clock.sleeps[1:]))


@pytest.mark.asyncio
async def test_one_request_per_second_gap_still_holds(tmp_path: Path) -> None:
    clock = FakeClock()
    urls = [
        "https://cdn.example/Injury-Report_2024-11-14_04PM.pdf",
        "https://cdn.example/Injury-Report_2024-11-14_05PM.pdf",
    ]

    def ok(_request: httpx.Request) -> httpx.Response:
        return _cdn("existing.meta.json")

    client, transport = _client(ok)
    report = await fetch_urls(
        urls, store=LocalInjuryReportStore(tmp_path), clock=clock, client=client
    )
    await client.aclose()
    assert report.paused is False
    assert transport.urls == urls
    assert clock.sleeps == [1.0]


@pytest.mark.asyncio
async def test_flag_off_does_not_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.scheduler import SchedulerService

    monkeypatch.setattr(
        "app.services.scheduler.settings.injury_pdf_fetch_enabled", False
    )
    called = {"fetch": 0, "observe": 0}

    async def fetch(_now: datetime | None = None) -> RunReport:
        called["fetch"] += 1
        raise AssertionError("fetched")

    async def observe(*_args: object, **_kwargs: object) -> PauseState:
        called["observe"] += 1
        raise AssertionError("observed")

    monkeypatch.setattr("app.services.injury_report_fetcher.fetch_current_slot", fetch)
    monkeypatch.setattr(
        "app.services.injury_report_monitor.observe_current_fetch", observe
    )
    await SchedulerService()._run_injury_pdf_fetch_job()
    assert called == {"fetch": 0, "observe": 0}
    assert Settings.model_fields["injury_pdf_fetch_enabled"].default is False


@pytest.mark.asyncio
async def test_scheduler_block_waits_longer_on_the_next_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.scheduler import SchedulerService

    monkeypatch.setattr(
        "app.services.scheduler.settings.injury_pdf_fetch_enabled", True
    )
    clock = FakeClock(datetime(2026, 3, 1, 18, 0, tzinfo=UTC))
    calls = {"n": 0}

    async def game_day(_now: datetime) -> bool:
        return True

    async def fetch(_now: datetime | None = None) -> RunReport:
        calls["n"] += 1
        return _blocked()

    service = SchedulerService()
    monkeypatch.setattr(service, "_injury_pdf_is_game_day", game_day)
    monkeypatch.setattr("app.services.injury_report_fetcher.fetch_current_slot", fetch)
    moment = datetime(2026, 3, 1, 18, 0, tzinfo=UTC)
    await service._run_injury_pdf_fetch_job(now=moment, clock=clock)
    await service._run_injury_pdf_fetch_job(now=moment, clock=clock)
    assert calls["n"] == 2
    assert clock.sleeps == [1.0, 2.0]


def test_ambiguous_counts_with_unmatched() -> None:
    """A non-G-League tie is an unresolved name. A G League tie is not."""
    from app.services.injury_report_monitor import unresolved_name_count

    assert unresolved_name_count(
        [
            "unmatched",
            "ambiguous",
            "exact_team_season",
            "unmatched_g_league",
            "ambiguous_g_league",
            None,
        ]
    ) == 2


def test_unmatched_name_rate_alert_is_a_stub(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=MONITOR):
        assert unmatched_name_rate_alert(match_method_populated=False) is None
        assert unmatched_name_rate_alert(match_method_populated=True) is None
    assert caplog.records == []
    scheduler = (ROOT / "backend/app/services/scheduler.py").read_text(encoding="utf-8")
    job = scheduler.split("async def _run_injury_pdf_fetch_job", 1)[1]
    job = job.split("async def _injury_pdf_is_game_day", 1)[0]
    assert "catalog" not in job
    assert "match_report_rows" not in job
    ingest = (ROOT / "backend/app/services/injury_report_ingest.py").read_text(
        encoding="utf-8"
    )
    fetch = ingest.split("async def ingest_fetch_results", 1)[1]
    fetch = fetch.split("\nasync def ", 1)[0]
    assert "catalog_from_database" in fetch
    assert "catalog=catalog" in fetch


@pytest.mark.asyncio
async def test_simulated_block_then_recovery(
    db: asyncpg.Connection,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A fixture CDN blocks, then returns the stand-in PDF.

    The drawn report is stored after that 200. The fixture body is not
    a parseable report, and it is not typed inline.
    """
    url = "https://cdn.example/Injury-Report_2024-01-15_05PM.pdf"
    phase = {"name": "block"}

    def handler(_request: httpx.Request) -> httpx.Response:
        if phase["name"] == "block":
            return _cdn("html_403.meta.json")
        return _cdn("existing.meta.json")

    clock = FakeClock(datetime(2024, 1, 15, 22, 31, tzinfo=UTC))
    client, transport = _client(handler)
    store = LocalInjuryReportStore(tmp_path)
    blocked = await fetch_urls([url], store=store, clock=clock, client=client)
    assert blocked.paused is True
    assert transport.urls == [url]
    moment = datetime(2024, 1, 15, 22, 31, tzinfo=UTC)
    pause = PauseState()
    with caplog.at_level(logging.INFO, logger=MONITOR):
        pause = await observe_current_fetch(
            blocked,
            moment=moment,
            game_day=True,
            clock=clock,
            pause=pause,
            conn=db,
        )
    failure = await db.fetchrow(
        """
        SELECT source, complete, rows_seen, rows_written, error
        FROM source_refreshes
        WHERE source = 'injuries_nba_official' AND refreshed_at = $1
        """,
        moment,
    )
    assert failure["complete"] is False
    assert failure["error"] == "fetch blocked: 403 body was html"
    assert clock.sleeps == [1.0]

    phase["name"] = "recover"
    recovered = await fetch_urls([url], store=store, clock=clock, client=client)
    await client.aclose()
    assert recovered.paused is False
    assert any(item.tag == "stored" for item in recovered.results)
    drawn = store.put_pdf(
        url,
        _pdf(),
        fetched_at=datetime(2024, 1, 15, 22, 30, 8, tzinfo=UTC),
        last_modified_raw="Mon, 15 Jan 2024 22:30:07 GMT",
        last_modified_utc="2024-01-15T22:30:00Z",
    )
    outcome = await ingest_report(db, drawn)
    assert outcome.tag == "stored"
    assert outcome.report_at is not None
    pause = await observe_current_fetch(
        recovered,
        moment=moment + timedelta(minutes=15),
        game_day=True,
        clock=clock,
        pause=pause,
        conn=db,
        outcomes=[outcome],
    )
    assert pause.consecutive == 0
    success = await db.fetchrow(
        """
        SELECT source, complete, rows_seen, rows_written, error
        FROM source_refreshes
        WHERE source = 'injuries_nba_official' AND refreshed_at = $1
        """,
        outcome.report_at,
    )
    assert success["complete"] is True
    assert success["rows_seen"] == 1
    assert success["error"] == "not_yet_submitted_rate=0.00"
    still_failed = await db.fetchval(
        """
        SELECT error FROM source_refreshes
        WHERE source = 'injuries_nba_official' AND refreshed_at = $1
        """,
        moment,
    )
    assert still_failed == "fetch blocked: 403 body was html"
    last = await last_successful_official_refresh(db)
    assert last == outcome.report_at
    logged = " ".join(record.message for record in caplog.records)
    assert PLAYER not in logged
    assert CLUB not in logged
    logging.getLogger("spo152.sim").info(
        "block row complete=%s error=%s",
        failure["complete"],
        failure["error"],
    )
    logging.getLogger("spo152.sim").info(
        "recovery row complete=%s rows_seen=%s rows_written=%s error=%s",
        success["complete"],
        success["rows_seen"],
        success["rows_written"],
        success["error"],
    )
