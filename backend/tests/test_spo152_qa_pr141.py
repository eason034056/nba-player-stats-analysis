"""QA checks for PR #141 (SPO-152) that the feature tests do not lock.

No HTTP client and no PDF bytes. CDN behavior is not replayed here.
Names and clubs are made up.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "backend" / "app"

from app.api.health import get_scheduler_status, health_check
from app.migrations.runner import upgrade
from app.ml.absence import official_source_covered
from app.ml.load import OFFICIAL_REFRESH_SQL, _official_refresh
from app.services.injury_report_fetcher import (
    BACKOFF_CAP_SECONDS,
    MIN_GAP_SECONDS,
    FakeClock,
    RateLimiter,
)
from app.services.injury_report_ingest import (
    injury_rows_as_of,
    record_official_refresh_error,
)
from app.services.injury_report_monitor import (
    PauseState,
    alert_missing_t_time_report,
    close_to_tip,
    fetch_failure_text,
    next_pause,
    note_nys_rate,
    nys_rate_at,
    observe_current_fetch,
    pause_after_failure,
    read_last_successful_official_refresh,
    t_time_report_present,
    write_nys_rate,
)
from app.services.injury_report_slots import decision_time, report_slot
from app.services.injury_report_types import Blocked, RunReport
from app.services.scheduler import INJURY_PDF_FETCH_CRON_MINUTE

MONITOR = "app.services.injury_report_monitor"
_Z_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_PRODUCTION_REFRESH_FILES = {
    "migrations/005_bdl_pit.sql",
    "migrations/006_injury_report_rows.sql",
    "ml/load.py",
    "services/injury_report_ingest.py",
    "services/injury_report_monitor.py",
    "services/lineup_service.py",
}


@pytest_asyncio.fixture
async def db(scratch_conn: asyncpg.Connection) -> asyncpg.Connection:
    applied = await upgrade(scratch_conn)
    assert applied[-1] == "007"
    return scratch_conn


def _blocked() -> RunReport:
    return RunReport(
        results=(
            Blocked(
                tag="blocked",
                url="https://cdn.example/report.pdf",
                reason="403 body was html",
            ),
        ),
        paused=True,
        requests_made=1,
    )


def _clean() -> RunReport:
    return RunReport(results=(), paused=False, requests_made=1)


def _job_source() -> str:
    text = (APP / "services" / "scheduler.py").read_text(encoding="utf-8")
    start = text.index("async def _run_injury_pdf_fetch_job")
    end = text.index("async def _monitor_injury_fetch_exception", start)
    return text[start:end]


async def _insert_refresh(
    db: asyncpg.Connection,
    refreshed_at: datetime,
    *,
    complete: bool,
    rows_seen: int,
    rows_written: int,
    error: str | None,
) -> None:
    await db.execute(
        """
        INSERT INTO source_refreshes (
            league, source, refreshed_at, complete, rows_seen, rows_written, error
        ) VALUES ('nba', 'injuries_nba_official', $1, $2, $3, $4, $5)
        """,
        refreshed_at,
        complete,
        rows_seen,
        rows_written,
        error,
    )


async def _refresh_row(
    db: asyncpg.Connection, refreshed_at: datetime
) -> asyncpg.Record:
    row = await db.fetchrow(
        """
        SELECT complete, rows_seen, rows_written, error
        FROM source_refreshes
        WHERE league = 'nba'
          AND source = 'injuries_nba_official'
          AND refreshed_at = $1
        """,
        refreshed_at,
    )
    assert row is not None
    return row


@pytest.mark.asyncio
async def test_later_failure_keeps_a_complete_row_and_its_counts(
    db: asyncpg.Connection,
) -> None:
    """SPO-157: a later error at the same instant stores the text only."""
    moment = datetime(2026, 5, 1, 18, 0, tzinfo=UTC)
    await _insert_refresh(
        db,
        moment,
        complete=True,
        rows_seen=7,
        rows_written=5,
        error=None,
    )
    await record_official_refresh_error(
        db, refreshed_at=moment, error="fetch timeout"
    )
    row = await _refresh_row(db, moment)
    assert row["complete"] is True
    assert row["rows_seen"] == 7
    assert row["rows_written"] == 5
    assert row["error"] == "fetch timeout"
    assert await db.fetchval(
        "SELECT count(*) FROM source_refreshes WHERE source = 'injuries_nba_official'"
    ) == 1


@pytest.mark.asyncio
async def test_nys_rate_write_does_not_replace_a_real_failure(
    db: asyncpg.Connection,
) -> None:
    """A rate line is written only when error is NULL or already a rate."""
    moment = datetime(2026, 5, 2, 18, 0, tzinfo=UTC)
    await _insert_refresh(
        db,
        moment,
        complete=True,
        rows_seen=2,
        rows_written=2,
        error="fetch http 503",
    )
    await db.execute(
        """
        INSERT INTO nba_injury_report_rows (
            league, report_at, game_date, matchup, team_name, player_raw,
            status, not_yet_submitted, all_players_available
        ) VALUES
            ('nba', $1, '2026-05-02', 'OWL@FOX', 'Example Owls', '',
             NULL, true, false),
            ('nba', $1, '2026-05-02', 'OWL@FOX', 'Sample Foxes', '',
             NULL, true, false)
        """,
        moment,
    )
    rate = await note_nys_rate(
        db,
        report_at=moment,
        now=moment,
        tips=[moment + timedelta(hours=1)],
    )
    assert rate == 1.0
    await write_nys_rate(db, refreshed_at=moment, rate=rate)
    row = await _refresh_row(db, moment)
    assert row["error"] == "fetch http 503"
    assert row["complete"] is True
    assert row["rows_seen"] == 2
    assert row["rows_written"] == 2


@pytest.mark.asyncio
async def test_later_real_failure_replaces_a_rate_line(
    db: asyncpg.Connection,
) -> None:
    """A later failure at the same instant overwrites a rate line.

    ``_INSERT_REFRESH`` assigns ``error = EXCLUDED.error`` whenever the
    conflict WHERE matches. A rate line is not a protected failure.
    """
    moment = datetime(2026, 5, 3, 18, 0, tzinfo=UTC)
    await _insert_refresh(
        db,
        moment,
        complete=True,
        rows_seen=8,
        rows_written=6,
        error="not_yet_submitted_rate=0.25",
    )
    await record_official_refresh_error(
        db, refreshed_at=moment, error="zero player lines"
    )
    row = await _refresh_row(db, moment)
    assert row["complete"] is True
    assert row["rows_seen"] == 8
    assert row["rows_written"] == 6
    assert row["error"] == "zero player lines"


@pytest.mark.asyncio
async def test_rate_line_still_counts_as_a_fresh_success(
    db: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Readers key off ``complete``. A rate in ``error`` does not hide the row."""
    tip = datetime(2024, 1, 16, 0, 0, tzinfo=UTC)
    decision = decision_time(tip)
    slot_at = report_slot(decision).instant.astimezone(UTC)
    assert slot_at <= decision
    await db.execute(
        """
        INSERT INTO seasons (league, season_start_year, label)
        VALUES ('nba', 2023, '2023-24')
        """
    )
    await db.execute(
        """
        INSERT INTO teams (league, bdl_team_id, abbreviation, full_name) VALUES
            ('nba', 9001, 'OWL', 'Example Owls'),
            ('nba', 9002, 'FOX', 'Sample Foxes')
        """
    )
    await db.execute(
        """
        INSERT INTO games (
            league, bdl_game_id, season, date, datetime_utc, status_state,
            season_type, home_team_id, visitor_team_id
        ) VALUES (
            'nba', 900001, 2023, '2024-01-15', $1, 'scheduled',
            'regular_season', 9002, 9001
        )
        """,
        tip,
    )
    await _insert_refresh(
        db,
        slot_at,
        complete=True,
        rows_seen=1,
        rows_written=1,
        error="not_yet_submitted_rate=0.00",
    )
    await db.execute(
        """
        INSERT INTO nba_injury_report_rows (
            league, report_at, game_date, matchup, team_name, player_raw,
            bdl_game_id, bdl_team_id, status, not_yet_submitted,
            all_players_available
        ) VALUES (
            'nba', $1, '2024-01-15', 'OWL@FOX', 'Example Owls', 'Zebra, Quinn',
            900001, 9001, 'Out', false, false
        )
        """,
        slot_at,
    )

    from app.services.injury_report_monitor import last_successful_official_refresh

    assert await last_successful_official_refresh(db) == slot_at
    covered = await db.fetchval(
        """
        SELECT source_covered(
            'nba', 'injuries_nba_official', $1, interval '90 minutes'
        )
        """,
        decision,
    )
    assert covered is True
    assert await t_time_report_present(db, tip) is True
    rows = await injury_rows_as_of(db, 900001, as_of=decision)
    assert len(rows) == 1
    assert rows[0]["player_raw"] == "Zebra, Quinn"

    loaded = [
        _official_refresh(record)
        for record in await db.fetch(OFFICIAL_REFRESH_SQL, "nba")
    ]
    assert loaded[0].complete is True
    assert "error" not in OFFICIAL_REFRESH_SQL
    assert official_source_covered(loaded, "nba", decision) is True

    class _Acquire:
        def __init__(self, conn: asyncpg.Connection) -> None:
            self._conn = conn

        async def __aenter__(self) -> asyncpg.Connection:
            return self._conn

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    class _Pool:
        def __init__(self, conn: asyncpg.Connection) -> None:
            self._conn = conn

        def acquire(self) -> _Acquire:
            return _Acquire(self._conn)

    from app.services.db import db_service

    monkeypatch.setattr(db_service, "_pool", _Pool(db))
    status = await get_scheduler_status()
    stamp = status["injury_report_last_success"]
    assert isinstance(stamp, str)
    assert stamp.endswith("Z")
    assert _Z_STAMP.match(stamp)
    assert "not_yet_submitted_rate" not in stamp
    assert "Zebra, Quinn" not in str(status)
    assert "Example Owls" not in str(status)


def test_production_readers_of_source_refreshes() -> None:
    """Every production file that names the table, and the one error filter."""
    found: set[str] = set()
    null_filters: list[str] = []
    for path in APP.rglob("*"):
        if path.suffix not in {".py", ".sql"}:
            continue
        text = path.read_text(encoding="utf-8")
        relative = path.relative_to(APP).as_posix()
        if "source_refreshes" in text:
            found.add(relative)
        for line in text.splitlines():
            if "error IS NULL" in line:
                null_filters.append(f"{relative}: {line.strip()}")
    assert found == _PRODUCTION_REFRESH_FILES
    assert null_filters == [
        "services/injury_report_monitor.py: "
        "AND (error IS NULL OR error LIKE 'not_yet_submitted_rate=%')"
    ]
    frontend = ROOT / "frontend"
    frontend_hits = [
        path.relative_to(ROOT).as_posix()
        for path in frontend.rglob("*")
        if path.is_file() and "source_refreshes" in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert frontend_hits == []


@pytest.mark.asyncio
async def test_pause_caps_at_sixty_seconds_and_resets_on_a_clean_fetch() -> None:
    state = PauseState()
    waits: list[float] = []
    blocked = _blocked()
    for _ in range(10):
        state, delay = next_pause(state, blocked)
        waits.append(delay)
    assert waits == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0, 60.0]
    assert max(waits) == BACKOFF_CAP_SECONDS
    assert all(later >= earlier for earlier, later in zip(waits, waits[1:]))

    held = PauseState(consecutive=0, last_wait=60.0)
    held_next, held_delay = next_pause(held, blocked)
    assert held_delay == 60.0
    assert held_next.last_wait == 60.0

    reset, reset_delay = next_pause(state, _clean())
    assert reset == PauseState()
    assert reset_delay == 0.0
    assert fetch_failure_text(_clean()) is None
    clock = FakeClock(datetime(2026, 5, 1, tzinfo=UTC))
    cleared = await pause_after_failure(clock, state, _clean())
    assert cleared == PauseState()
    assert clock.sleeps == []


def test_paused_branch_does_not_return_before_the_monitor() -> None:
    """The pause warning falls through. The post-run sleep is inside the job."""
    job = _job_source()
    paused_at = job.index("if report.paused:")
    monitor_at = job.index("await self._monitor_injury_fetch(")
    between = job[paused_at:monitor_at]
    assert "return" not in between
    assert "ingest_fetch_results" in between

    flag_at = job.index("if not settings.injury_pdf_fetch_enabled:")
    fetch_at = job.index("fetch_current_slot")
    assert "return" in job[flag_at:fetch_at]
    gate_at = job.index("if not game_day:")
    assert gate_at < fetch_at
    assert "return" in job[gate_at:fetch_at]

    scheduler = (APP / "services" / "scheduler.py").read_text(encoding="utf-8")
    registration = scheduler.split('id="injury_pdf_fetch_current"', 1)[0][-600:]
    assert "max_instances=1" in registration
    assert "coalesce=True" in registration
    assert INJURY_PDF_FETCH_CRON_MINUTE == "0,15,30,45"
    assert BACKOFF_CAP_SECONDS == 60.0
    assert BACKOFF_CAP_SECONDS < 15 * 60
    defaults = scheduler.split("job_defaults={", 1)[1].split("}", 1)[0]
    assert "'max_instances': 1" in defaults
    assert "'misfire_grace_time': 3600" in defaults

    fetcher = (APP / "services" / "injury_report_fetcher.py").read_text(encoding="utf-8")
    slot = fetcher.split("async def fetch_current_slot", 1)[1]
    slot = slot.split("def _default_store", 1)[0]
    assert "min_gap" not in slot
    assert "RateLimiter(clock)" in fetcher


@pytest.mark.asyncio
async def test_post_run_wait_is_inside_the_job_and_skipped_off_the_slate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.scheduler import SchedulerService

    clock = FakeClock(datetime(2026, 3, 1, 18, 0, tzinfo=UTC))
    moment = datetime(2026, 3, 1, 18, 0, tzinfo=UTC)
    calls = {"fetch": 0, "ingest": 0, "game_day": 0}

    async def fetch(_now: datetime | None = None) -> RunReport:
        calls["fetch"] += 1
        return _blocked()

    async def ingest(_report: object) -> list[object]:
        calls["ingest"] += 1
        return []

    async def game_day(_now: datetime) -> bool:
        calls["game_day"] += 1
        return True

    monkeypatch.setattr(
        "app.services.scheduler.settings.injury_pdf_fetch_enabled", False
    )
    monkeypatch.setattr(
        "app.services.injury_report_fetcher.fetch_current_slot", fetch
    )
    monkeypatch.setattr(
        "app.services.injury_report_ingest.ingest_fetch_results", ingest
    )
    service = SchedulerService()
    monkeypatch.setattr(service, "_injury_pdf_is_game_day", game_day)
    await service._run_injury_pdf_fetch_job(now=moment, clock=clock)
    assert calls == {"fetch": 0, "ingest": 0, "game_day": 0}
    assert clock.sleeps == []

    monkeypatch.setattr(
        "app.services.scheduler.settings.injury_pdf_fetch_enabled", True
    )

    async def not_a_game_day(_now: datetime) -> bool:
        calls["game_day"] += 1
        return False

    monkeypatch.setattr(service, "_injury_pdf_is_game_day", not_a_game_day)
    await service._run_injury_pdf_fetch_job(now=moment, clock=clock)
    assert calls["fetch"] == 0
    assert calls["ingest"] == 0
    assert clock.sleeps == []

    monkeypatch.setattr(service, "_injury_pdf_is_game_day", game_day)
    await service._run_injury_pdf_fetch_job(now=moment, clock=clock)
    assert calls["fetch"] == 1
    assert calls["ingest"] == 1
    assert clock.sleeps == [1.0]
    assert service._injury_pdf_pause is not None
    assert service._injury_pdf_pause.last_wait == 1.0

    async def recover(_now: datetime | None = None) -> RunReport:
        calls["fetch"] += 1
        return _clean()

    monkeypatch.setattr(
        "app.services.injury_report_fetcher.fetch_current_slot", recover
    )
    await service._run_injury_pdf_fetch_job(now=moment, clock=clock)
    assert clock.sleeps == [1.0]
    assert service._injury_pdf_pause == PauseState()


@pytest.mark.asyncio
async def test_request_gap_stays_one_second() -> None:
    assert MIN_GAP_SECONDS == 1.0
    clock = FakeClock(datetime(2026, 5, 1, tzinfo=UTC))
    limiter = RateLimiter(clock)
    await limiter.acquire()
    await limiter.acquire()
    assert clock.sleeps == [MIN_GAP_SECONDS]


@pytest.mark.asyncio
async def test_game_day_fetch_failure_logs_error(
    db: asyncpg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    moment = datetime(2026, 5, 4, 18, 0, tzinfo=UTC)
    clock = FakeClock(moment)
    with caplog.at_level(logging.INFO, logger=MONITOR):
        await observe_current_fetch(
            _blocked(),
            moment=moment,
            game_day=True,
            clock=clock,
            pause=PauseState(),
            conn=db,
        )
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "injury report fetch failed on a game day" in errors[0].message
    assert "cdn.example" not in errors[0].message
    assert clock.sleeps == [1.0]
    caplog.clear()
    quiet = FakeClock(moment)
    with caplog.at_level(logging.DEBUG, logger=MONITOR):
        returned = await observe_current_fetch(
            _blocked(),
            moment=moment,
            game_day=False,
            clock=quiet,
            pause=PauseState(),
            conn=db,
        )
    assert caplog.records == []
    assert quiet.sleeps == []
    assert returned == PauseState()


def test_missing_t_time_report_logs_error_at_the_boundary(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tip = datetime(2026, 3, 1, 23, 0, tzinfo=UTC)
    at_t = decision_time(tip)
    assert at_t == tip - timedelta(hours=3)
    with caplog.at_level(logging.ERROR, logger=MONITOR):
        alert_missing_t_time_report(now=at_t, tip=tip, present=False)
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.ERROR
    assert "injury report missing at T" in caplog.records[0].message
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=MONITOR):
        alert_missing_t_time_report(
            now=at_t - timedelta(seconds=1), tip=tip, present=False
        )
        alert_missing_t_time_report(now=at_t, tip=tip, present=True)
        alert_missing_t_time_report(now=tip, tip=tip, present=True)
    assert caplog.records == []


@pytest.mark.asyncio
async def test_nys_warning_uses_row_rate_and_the_half_open_window(
    db: asyncpg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """Denominator is every row. The window is [tip - 3h, tip)."""
    report_at = datetime(2026, 3, 1, 20, 0, tzinfo=UTC)
    tip = datetime(2026, 3, 1, 23, 0, tzinfo=UTC)
    at_t = tip - timedelta(hours=3)
    await db.execute(
        """
        INSERT INTO nba_injury_report_rows (
            league, report_at, game_date, matchup, team_name, player_raw,
            status, not_yet_submitted, all_players_available
        ) VALUES
            ('nba', $1, '2026-03-01', 'OWL@FOX', 'Example Owls', 'Zebra, Quinn',
             'Out', false, false),
            ('nba', $1, '2026-03-01', 'OWL@FOX', 'Example Owls', '',
             NULL, true, false),
            ('nba', $1, '2026-03-01', 'ANT@BAT', 'Sample Foxes', 'Poe, Edgar',
             'Out', false, false),
            ('nba', $1, '2026-03-01', 'ANT@BAT', 'Sample Foxes', '',
             NULL, false, true)
        """,
        report_at,
    )
    # 1 NOT YET SUBMITTED row / 4 rows. Named players: 0/2. Games: 1/2.
    rate = await nys_rate_at(db, report_at)
    assert rate == 0.25
    with caplog.at_level(logging.WARNING, logger=MONITOR):
        assert await note_nys_rate(
            db, report_at=report_at, now=at_t, tips=[tip]
        ) == 0.25
    assert caplog.records == []

    half_at = datetime(2026, 3, 2, 20, 0, tzinfo=UTC)
    await db.execute(
        """
        INSERT INTO nba_injury_report_rows (
            league, report_at, game_date, matchup, team_name, player_raw,
            status, not_yet_submitted, all_players_available
        ) VALUES
            ('nba', $1, '2026-03-02', 'OWL@FOX', 'Example Owls', '',
             NULL, true, false),
            ('nba', $1, '2026-03-02', 'OWL@FOX', 'Sample Foxes', 'Zebra, Quinn',
             'Out', false, false)
        """,
        half_at,
    )
    assert await nys_rate_at(db, half_at) == 0.5
    assert close_to_tip(at_t, tip) is True
    assert close_to_tip(tip, tip) is False
    assert close_to_tip(at_t - timedelta(seconds=1), tip) is False
    with caplog.at_level(logging.WARNING, logger=MONITOR):
        await note_nys_rate(db, report_at=half_at, now=at_t, tips=[tip])
        warnings = [
            record for record in caplog.records if record.levelno == logging.WARNING
        ]
        assert len(warnings) == 1
        assert warnings[0].levelno == logging.WARNING
        assert "not_yet_submitted rate" in warnings[0].message
        caplog.clear()
        await note_nys_rate(db, report_at=half_at, now=tip, tips=[tip])
        await note_nys_rate(
            db,
            report_at=half_at,
            now=at_t - timedelta(seconds=1),
            tips=[tip],
        )
    assert caplog.records == []


@pytest.mark.asyncio
async def test_zero_rows_do_not_divide(
    db: asyncpg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    empty_at = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    await _insert_refresh(
        db,
        empty_at,
        complete=True,
        rows_seen=0,
        rows_written=0,
        error=None,
    )
    with caplog.at_level(logging.WARNING, logger=MONITOR):
        assert await nys_rate_at(db, empty_at) is None
        assert await note_nys_rate(
            db,
            report_at=empty_at,
            now=empty_at,
            tips=[empty_at + timedelta(hours=1)],
        ) is None
    assert caplog.records == []
    row = await _refresh_row(db, empty_at)
    assert row["error"] is None
    assert row["complete"] is True


@pytest.mark.asyncio
async def test_scheduler_status_without_a_pool_is_null_and_a_stamp_ends_in_z(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.db import db_service

    monkeypatch.setattr(db_service, "_pool", None)
    assert db_service.is_connected is False
    assert await read_last_successful_official_refresh() is None
    idle = await get_scheduler_status()
    assert idle["injury_report_last_success"] is None
    assert "player_raw" not in idle
    assert "pdf" not in idle

    health = await health_check()
    assert set(health.model_dump().keys()) == {"ok", "service", "time"}

    async def reader() -> datetime:
        return datetime(2026, 3, 1, 13, 0, tzinfo=timezone(timedelta(hours=-5)))

    monkeypatch.setattr(
        "app.services.injury_report_monitor.read_last_successful_official_refresh",
        reader,
    )
    status = await get_scheduler_status()
    assert status["injury_report_last_success"] == "2026-03-01T18:00:00Z"
    assert status["injury_report_last_success"].endswith("Z")
    assert "Zebra" not in str(status)
