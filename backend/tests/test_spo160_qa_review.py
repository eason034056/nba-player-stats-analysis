"""QA checks for the SPO-160 injury-report backfill.

HTTP bodies and PDF bytes are loaded from tests/fixtures/spo160_qa.
The names in those files are made up. Nothing here calls NBA.com or
BALLDONTLIE, and this module does not draw PDF bytes. Postgres is the
scratch server named by DATABASE_URL.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import subprocess
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import asyncpg
import httpx
import pytest

import app.backfill.injury_reports as injury_reports
import app.services.injury_report_store as injury_store
from app.backfill import cli
from app.backfill.injury_reports import (
    GameTip,
    plan_dates,
    run_injury_backfill,
    run_injury_season,
)
from app.migrations.runner import upgrade
from app.services.injury_report_fetcher import FakeClock
from app.services.injury_report_ingest import OFFICIAL_SOURCE, ingest_report
from app.services.injury_report_slots import decision_time, report_slot, slots_for_tips
from app.services.injury_report_store import LocalInjuryReportStore
from app.settings import Settings

ET = ZoneInfo("America/New_York")
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "spo160_qa"
REPO = Path(__file__).resolve().parents[2]
TODAY = date(2026, 11, 29)

TIP_A = datetime(2024, 11, 15, 0, 0, tzinfo=UTC)
TIP_B = datetime(2024, 11, 16, 0, 0, tzinfo=UTC)
TIP_LATER = datetime(2025, 12, 24, 0, 0, tzinfo=UTC)
SPRING_TIP = datetime(2024, 3, 10, 10, 0, tzinfo=UTC)
FALL_FIRST = datetime(2024, 11, 3, 8, 30, tzinfo=UTC)
FALL_SECOND = datetime(2024, 11, 3, 9, 30, tzinfo=UTC)
SAME_DAY_LATE = datetime(2024, 11, 15, 3, 0, tzinfo=UTC)


def _load_response(meta_name: str) -> httpx.Response:
    """One HTTP response whose status, headers, and body come from a fixture file."""
    meta = json.loads((FIXTURES / meta_name).read_text(encoding="utf-8"))
    body = (FIXTURES / meta["body_file"]).read_bytes()
    headers = {str(key): str(value) for key, value in meta["headers"].items()}
    return httpx.Response(int(meta["status"]), headers=headers, content=body)


class RecordingTransport(httpx.AsyncBaseTransport):
    """Records each request. The handler returns a fixture response."""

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


def _by_filename(metas: dict[str, str]):
    """Map a CDN filename to a fixture meta. Any other name is the XML 403."""

    def handler(request: httpx.Request) -> httpx.Response:
        name = str(request.url).rsplit("/", 1)[-1]
        return _load_response(metas.get(name, "http_403_xml.meta.json"))

    return handler


def _filename(tip: datetime) -> str:
    return slots_for_tips([tip])[0].filename


def _done_files(store: LocalInjuryReportStore) -> list[Path]:
    root = store.root / "_checkpoints"
    if not root.is_dir():
        return []
    return sorted(root.rglob("*.done"))


def _with_database(url: str, database: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, f"/{database}", parts.query, parts.fragment))


async def _prepare(conn: asyncpg.Connection, games: list[tuple]) -> None:
    """Apply migrations and insert synthetic games."""
    await upgrade(conn)
    for year in sorted({row[1] for row in games}):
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


async def _run(
    conn: asyncpg.Connection,
    store: LocalInjuryReportStore,
    handler,
    *,
    season: int = 2024,
    dry_run: bool = False,
    no_fetch: bool = False,
    restart: bool = False,
):
    clock = FakeClock()
    client, transport = _client(handler, clock)
    report = await run_injury_season(
        conn,
        season=season,
        store=store,
        clock=clock,
        client=client,
        dry_run=dry_run,
        no_fetch=no_fetch,
        restart=restart,
    )
    await client.aclose()
    return report, transport, clock


def _use_scratch(games: list[tuple], fn) -> object:
    """Create a throwaway database, seed it, call fn(dsn), then drop it."""
    admin = os.environ["DATABASE_URL"]
    name = f"spo160qa_{uuid.uuid4().hex[:8]}"

    async def _create() -> str:
        conn = await asyncpg.connect(admin)
        await conn.execute(f'CREATE DATABASE "{name}"')
        await conn.close()
        dsn = _with_database(admin, name)
        conn = await asyncpg.connect(dsn)
        await _prepare(conn, games)
        await conn.close()
        return dsn

    dsn = asyncio.run(_create())
    try:
        return fn(dsn)
    finally:

        async def _drop() -> None:
            conn = await asyncpg.connect(admin)
            await conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
            await conn.close()

        asyncio.run(_drop())


# ---------------------------------------------------------------------------
# Slots, ignore path, marker write
# ---------------------------------------------------------------------------


def test_fixtures_are_files_and_this_module_does_not_draw_pdfs() -> None:
    """The QA module loads bodies from the fixture directory."""
    assert (FIXTURES / "report_out.bin").is_file()
    assert (FIXTURES / "http_429.meta.json").is_file()
    meta = json.loads((FIXTURES / "pdf_out.meta.json").read_text(encoding="utf-8"))
    assert meta["synthetic"] is True


def test_plan_uses_one_eastern_t_slot_per_game_including_dst() -> None:
    """Each tip becomes T in Eastern time. Shared T files collapse to one slot."""
    games = [
        GameTip(1, 2023, date(2024, 3, 10), SPRING_TIP),
        GameTip(2, 2024, date(2024, 11, 3), FALL_FIRST),
        GameTip(3, 2024, date(2024, 11, 3), FALL_SECOND),
        GameTip(4, 2024, date(2024, 11, 14), TIP_A),
        GameTip(5, 2024, date(2024, 11, 14), SAME_DAY_LATE),
    ]
    plans = {plan.game_date: plan for plan in plan_dates(games)}
    spring = plans[date(2024, 3, 10)]
    fall = plans[date(2024, 11, 3)]
    same = plans[date(2024, 11, 14)]
    assert [slot.filename for slot in spring.slots] == ["Injury-Report_2024-03-10_01AM.pdf"]
    assert report_slot(decision_time(SPRING_TIP)).filename == spring.slots[0].filename
    assert len(fall.games) == 2
    assert [slot.filename for slot in fall.slots] == ["Injury-Report_2024-11-03_01AM.pdf"]
    first_local = decision_time(FALL_FIRST).astimezone(ET)
    second_local = decision_time(FALL_SECOND).astimezone(ET)
    assert first_local.utcoffset() != second_local.utcoffset()
    assert (first_local.hour, first_local.minute) == (1, 30)
    assert (second_local.hour, second_local.minute) == (1, 30)
    assert {slot.filename for slot in same.slots} == {
        "Injury-Report_2024-11-14_03PM.pdf",
        "Injury-Report_2024-11-14_06PM.pdf",
    }
    assert len(same.slots) == len(slots_for_tips([TIP_A, SAME_DAY_LATE]))


def test_done_marker_path_is_gitignored_only_under_the_cache_name() -> None:
    """The default cache is outside the repo. A repo path named nba-injury-pdf is ignored."""
    default = Settings.model_fields["injury_pdf_dir"].default
    assert default == "/workspace/nba-injury-pdf"
    assert not str(default).startswith(str(REPO))
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", "nba-injury-pdf/_checkpoints/injury_reports/2024/2024-11-14.done"],
        cwd=REPO,
        check=False,
    )
    other = subprocess.run(
        ["git", "check-ignore", "-q", "docs/not-a-cache-marker.done"],
        cwd=REPO,
        check=False,
    )
    assert ignored.returncode == 0
    assert other.returncode == 1


def test_done_marker_write_is_temp_then_rename() -> None:
    """The .done marker uses a temp file and os.replace, the same way a PDF does."""
    marker = inspect.getsource(injury_reports._mark_done)
    pdf_write = inspect.getsource(injury_store._replace)
    assert "write_text" not in marker
    assert "os.replace" in marker
    assert "os.replace" in pdf_write


# ---------------------------------------------------------------------------
# Resume, cache loss, idempotent upsert
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_crash_mid_day_leaves_no_done_marker(
    scratch_conn: asyncpg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception during the second ingest commits the first PDF and writes no marker."""
    await _prepare(
        scratch_conn,
        [
            (1, 2024, date(2024, 11, 14), TIP_A, False),
            (2, 2024, date(2024, 11, 15), TIP_B, False),
        ],
    )
    store = LocalInjuryReportStore(tmp_path / "pdfs")
    calls = {"n": 0}

    async def boom(conn: asyncpg.Connection, stored: object, **kwargs: object) -> object:
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("crash mid-day")
        return await ingest_report(conn, stored, **kwargs)

    monkeypatch.setattr(injury_reports, "ingest_report", boom)
    handler = _by_filename({_filename(TIP_A): "pdf_out.meta.json", _filename(TIP_B): "pdf_out.meta.json"})
    with pytest.raises(RuntimeError, match="crash mid-day"):
        await _run(scratch_conn, store, handler)
    assert calls["n"] == 2
    assert _done_files(store) == []
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == 2

    monkeypatch.setattr(injury_reports, "ingest_report", ingest_report)
    again, transport, _clock = await _run(scratch_conn, store, handler)
    assert again.rows_written == 0
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == 2
    assert {path.name for path in _done_files(store)} == {"2024-11-14.done", "2024-11-15.done"}
    assert transport.urls == []


@pytest.mark.asyncio
async def test_done_marker_is_absent_until_ingest_returns(
    scratch_conn: asyncpg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marker is written after ingest_report returns, which is after its commit."""
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 14), TIP_A, False)])
    store = LocalInjuryReportStore(tmp_path / "pdfs")
    seen: list[int] = []

    async def spy(conn: asyncpg.Connection, stored: object, **kwargs: object) -> object:
        seen.append(len(_done_files(store)))
        outcome = await ingest_report(conn, stored, **kwargs)
        seen.append(len(_done_files(store)))
        return outcome

    monkeypatch.setattr(injury_reports, "ingest_report", spy)
    await _run(scratch_conn, store, _by_filename({_filename(TIP_A): "pdf_out.meta.json"}))
    assert seen == [0, 0]
    assert [path.name for path in _done_files(store)] == ["2024-11-14.done"]


@pytest.mark.asyncio
async def test_empty_done_file_is_not_treated_as_finished(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """A zero-byte marker is ignored. The date is ingested again and writes 0 rows."""
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 14), TIP_A, False)])
    store = LocalInjuryReportStore(tmp_path / "pdfs")
    handler = _by_filename({_filename(TIP_A): "pdf_out.meta.json"})
    first, _transport, _clock = await _run(scratch_conn, store, handler)
    assert first.rows_written == 2
    before = await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows")
    path = injury_reports._done_path(store.root, 2024, date(2024, 11, 14))
    path.write_bytes(b"")
    again, _transport, _clock = await _run(scratch_conn, store, handler)
    assert again.ingest_calls > 0
    assert again.rows_written == 0
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == before
    rewritten = path.read_bytes()
    assert len(rewritten) > 0


@pytest.mark.asyncio
async def test_wiped_cache_and_a_new_directory_rerun_write_zero_rows(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """Losing the cache, or starting on an empty directory, fetches again and inserts nothing new."""
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 14), TIP_A, False)])
    store = LocalInjuryReportStore(tmp_path / "pdfs")
    handler = _by_filename({_filename(TIP_A): "pdf_out.meta.json"})
    first, _transport, _clock = await _run(scratch_conn, store, handler)
    assert first.rows_written == 2
    shutil.rmtree(store.root)
    second, transport, _clock = await _run(scratch_conn, store, handler)
    assert transport.urls
    assert second.rows_written == 0
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == 2

    other = LocalInjuryReportStore(tmp_path / "other-machine")
    third, transport3, _clock = await _run(scratch_conn, other, handler)
    assert transport3.urls
    assert third.rows_written == 0
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == 2
    assert _done_files(other)


@pytest.mark.asyncio
async def test_upstream_status_change_updates_one_row_only_when_the_pdf_is_reread(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """A warm cache ignores a new CDN body. Replacing that file updates the one changed status."""
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 14), TIP_A, False)])
    store = LocalInjuryReportStore(tmp_path / "pdfs")
    url = slots_for_tips([TIP_A])[0]
    out_handler = _by_filename({url.filename: "pdf_out.meta.json"})
    changed_handler = _by_filename({url.filename: "pdf_questionable.meta.json"})
    first, _transport, _clock = await _run(scratch_conn, store, out_handler)
    assert first.rows_written == 2

    held, transport, _clock = await _run(scratch_conn, store, changed_handler)
    assert transport.urls == []
    assert held.rows_written == 0
    assert await scratch_conn.fetchval(
        "SELECT count(*) FROM nba_injury_report_rows WHERE status = 'Out'"
    ) == 1

    restarted, transport, _clock = await _run(
        scratch_conn, store, changed_handler, restart=True
    )
    assert transport.urls == []
    assert restarted.requests_made == 0
    assert await scratch_conn.fetchval(
        "SELECT count(*) FROM nba_injury_report_rows WHERE status = 'Out'"
    ) == 1

    pdf_path, sidecar = store.paths_for(url.url)
    pdf_path.unlink()
    sidecar.unlink()
    updated, transport, _clock = await _run(
        scratch_conn, store, changed_handler, restart=True
    )
    assert transport.urls == [url.url]
    assert updated.rows_written == 1
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == 2
    assert await scratch_conn.fetchval(
        "SELECT count(*) FROM nba_injury_report_rows WHERE status = 'Questionable'"
    ) == 1
    assert await scratch_conn.fetchval(
        "SELECT count(*) FROM nba_injury_report_rows WHERE status = 'Out'"
    ) == 0
    assert await scratch_conn.fetchval(
        "SELECT count(*) FROM nba_injury_report_rows WHERE not_yet_submitted"
    ) == 1


@pytest.mark.asyncio
async def test_later_failure_does_not_flip_a_complete_source_refresh(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """A later zero-row failure records error and leaves complete and rows_written."""
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 14), TIP_A, False)])
    store = LocalInjuryReportStore(tmp_path / "pdfs")
    url = slots_for_tips([TIP_A])[0]
    await _run(scratch_conn, store, _by_filename({url.filename: "pdf_out.meta.json"}))
    pdf_path, _sidecar = store.paths_for(url.url)
    pdf_path.write_bytes((FIXTURES / "report_header_only.bin").read_bytes())
    failed, _transport, _clock = await _run(
        scratch_conn, store, _by_filename({url.filename: "pdf_header_only.meta.json"})
    )
    assert failed.rows_written == 0
    refresh = await scratch_conn.fetchrow(
        """
        SELECT count(*) AS n,
               bool_and(complete) AS complete,
               max(rows_written) AS rows_written,
               count(*) FILTER (WHERE error IS NOT NULL) AS errors
        FROM source_refreshes
        WHERE source = $1
        """,
        OFFICIAL_SOURCE,
    )
    assert refresh["n"] == 1
    assert refresh["complete"] is True
    assert refresh["rows_written"] == 2
    assert refresh["errors"] == 1
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == 2


# ---------------------------------------------------------------------------
# Pause, gap, dry-run
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("meta_name", ["http_429.meta.json", "http_500.meta.json"])
async def test_five_retryable_failures_stop_later_dates_and_later_seasons(
    scratch_conn: asyncpg.Connection, tmp_path: Path, meta_name: str
) -> None:
    """Five 429 or 5xx responses pause the run. The next season is not started."""
    await _prepare(
        scratch_conn,
        [
            (1, 2024, date(2024, 11, 14), TIP_A, False),
            (2, 2024, date(2024, 11, 15), TIP_B, False),
            (3, 2025, date(2025, 12, 23), TIP_LATER, False),
        ],
    )
    clock = FakeClock()
    client, transport = _client(lambda _request: _load_response(meta_name), clock)
    store = LocalInjuryReportStore(tmp_path / "pdfs")
    reports = await run_injury_backfill(
        scratch_conn,
        seasons=[2024, 2025],
        store=store,
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=frozenset(),
    )
    await client.aclose()
    assert len(reports) == 1
    assert reports[0].season == 2024
    assert reports[0].paused is True
    assert len(transport.urls) == 5
    assert _filename(TIP_B) not in {url.rsplit("/", 1)[-1] for url in transport.urls}
    assert _filename(TIP_LATER) not in {url.rsplit("/", 1)[-1] for url in transport.urls}
    assert _done_files(store) == []
    assert clock.sleeps == [1.0, 2.0, 4.0, 8.0]
    assert all(delay >= 1.0 for delay in clock.sleeps)


@pytest.mark.asyncio
async def test_html_403_pauses_on_the_first_response(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """An HTML 403 is a block, not a retry. One response stops the rest of the run."""
    await _prepare(
        scratch_conn,
        [
            (1, 2024, date(2024, 11, 14), TIP_A, False),
            (2, 2024, date(2024, 11, 15), TIP_B, False),
            (3, 2025, date(2025, 12, 23), TIP_LATER, False),
        ],
    )
    clock = FakeClock()
    client, transport = _client(lambda _request: _load_response("http_403_html.meta.json"), clock)
    reports = await run_injury_backfill(
        scratch_conn,
        seasons=[2024, 2025],
        store=LocalInjuryReportStore(tmp_path / "pdfs"),
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=frozenset(),
    )
    await client.aclose()
    assert len(reports) == 1
    assert reports[0].paused is True
    assert len(transport.urls) == 1
    assert "403 body was html" in (reports[0].pause_reason or "")
    assert "paused:" in injury_reports.format_coverage(reports[0])


@pytest.mark.asyncio
async def test_four_failures_do_not_pause_and_success_resets_the_streak(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """Four 429s then a PDF do not pause. The next URL gets its own streak of four."""
    await _prepare(
        scratch_conn,
        [
            (1, 2024, date(2024, 11, 14), TIP_A, False),
            (2, 2024, date(2024, 11, 15), TIP_B, False),
        ],
    )
    sequence = ["http_429.meta.json"] * 4 + ["pdf_out.meta.json"]
    sequence += ["http_429.meta.json"] * 4 + ["pdf_out.meta.json"]
    cursor = {"i": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        meta_name = sequence[cursor["i"]]
        cursor["i"] += 1
        return _load_response(meta_name)

    report, transport, clock = await _run(
        scratch_conn, LocalInjuryReportStore(tmp_path / "pdfs"), handler
    )
    assert report.paused is False
    assert len(transport.urls) == 10
    assert cursor["i"] == 10
    names = [url.rsplit("/", 1)[-1] for url in transport.urls]
    assert names.count(_filename(TIP_A)) == 5
    assert names.count(_filename(TIP_B)) == 5
    gaps = [later - earlier for earlier, later in zip(transport.times, transport.times[1:])]
    assert gaps
    assert all(gap >= 1.0 for gap in gaps)
    assert 30.0 not in clock.sleeps
    assert clock.sleeps[0] == 1.0


def test_pause_cli_exits_1_and_prints_the_pause(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command's exit code is 1 when the fetcher pauses, and the summary says so."""
    games = [
        (1, 2024, date(2024, 11, 14), TIP_A, False),
        (2, 2024, date(2024, 11, 15), TIP_B, False),
    ]

    def _invoke(dsn: str) -> tuple[int, str]:
        clock = FakeClock()
        client, _transport = _client(lambda _request: _load_response("http_429.meta.json"), clock)
        code = cli.main(
            [
                "--data", "injury_reports", "--season", "2024",
                "--dsn-env", "SPO160_QA_DSN", "--pdf-dir", str(tmp_path / "pdfs"),
            ],
            today=TODAY,
            client=client,
            clock=clock,
        )
        del dsn
        return code, capsys.readouterr().out

    def _run_cli(dsn: str) -> tuple[int, str]:
        os.environ["SPO160_QA_DSN"] = dsn
        try:
            return _invoke(dsn)
        finally:
            os.environ.pop("SPO160_QA_DSN", None)

    code, text = _use_scratch(games, _run_cli)
    assert code == 1
    assert "paused:" in text
    assert "later dates were not requested" in text


@pytest.mark.asyncio
async def test_dry_run_makes_no_requests_and_writes_no_rows_refreshes_or_markers(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """Dry-run does not call the CDN. It writes no injury rows, no refresh row, and no marker."""
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 14), TIP_A, False)])
    store = LocalInjuryReportStore(tmp_path / "pdfs")
    before_rows = await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows")
    before_refreshes = await scratch_conn.fetchval("SELECT count(*) FROM source_refreshes")
    report, transport, _clock = await _run(
        scratch_conn,
        store,
        _by_filename({_filename(TIP_A): "pdf_out.meta.json"}),
        dry_run=True,
    )
    assert transport.urls == []
    assert report.rows_written == 0
    assert report.rows_parsed == 0
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == before_rows
    assert await scratch_conn.fetchval("SELECT count(*) FROM source_refreshes") == before_refreshes
    assert _done_files(store) == []
    assert list(store.root.rglob("*.pdf")) == []

    quiet, transport2, _clock = await _run(
        scratch_conn,
        store,
        _by_filename({}),
        dry_run=True,
        no_fetch=True,
    )
    assert transport2.urls == []
    assert quiet.requests_made == 0
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == 0
