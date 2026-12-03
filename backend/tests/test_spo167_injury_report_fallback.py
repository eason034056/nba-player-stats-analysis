"""SPO-167: 2020-21 is allowed, and a missing T file uses an earlier PDF.

The PDFs are drawn in memory. The player name is made up. CDN responses
replay the recorded fixtures in ``fixtures/nba_injury_cdn`` (status and
headers only). No test calls the NBA CDN. No real PDF bytes are stored
in git.
"""

from __future__ import annotations

import io
import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import asyncpg
import httpx
import pytest
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.backfill.injury_reports import injury_season_list, run_injury_season
from app.migrations.runner import upgrade
from app.services.injury_report_fetcher import FakeClock
from app.services.injury_report_slots import (
    FALLBACK_WINDOW,
    candidate_slots,
    choose_posted_report,
    decision_time,
    parse_season_start_year,
    report_slot,
)
from app.services.injury_report_store import LocalInjuryReportStore
from app.services.injury_report_types import Missing, Stored
from app.settings import Settings
from tests.test_spo157_qa_review import _b_line, _layout_b

ET = ZoneInfo("America/New_York")
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "nba_injury_cdn"
PLAYER = "Zzample, Quinn"

DATE_X = 40
TIME_X = 140
MATCH_X = 250
TEAM_X = 370
PLAYER_X = 560
STATUS_X = 760
REASON_X = 900


def _pdf(title: str) -> bytes:
    """One synthetic report. ``title`` is the Eastern clock on the page."""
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
    pdf.drawString(DATE_X, 500, "12/22/2020")
    pdf.drawString(TIME_X, 500, "07:00 (ET)")
    pdf.drawString(MATCH_X, 500, "AAA@BBB")
    pdf.drawString(TEAM_X, 500, "Sample Foxes")
    pdf.drawString(PLAYER_X, 500, PLAYER)
    pdf.drawString(STATUS_X, 500, "Out")
    pdf.drawString(REASON_X, 500, "Rest")
    pdf.save()
    return buffer.getvalue()


def _title(moment: datetime) -> str:
    """Title clock for ``moment``. Hour files are the HH:30 report."""
    local = moment.astimezone(ET)
    hour = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    return f"{local.month:02d}/{local.day:02d}/{local.year % 100:02d} {hour}:{local.minute:02d} {suffix}"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _cdn(meta_name: str) -> httpx.Response:
    """One CDN response from ``fixtures/nba_injury_cdn``."""
    meta = _load(meta_name)
    body_name = meta.get("body_file") or meta.get("replay_body")
    if not isinstance(body_name, str):
        raise AssertionError(f"{meta_name} has no body file")
    copied = {str(key): str(value) for key, value in meta["headers"].items()}
    body = (FIXTURES / body_name).read_bytes()
    return httpx.Response(int(meta["status"]), headers=copied, content=body)


def _pdf_response(body: bytes) -> httpx.Response:
    """Recorded 200 headers, with a reportlab body in place of the stand-in bytes."""
    recorded = _cdn("existing.meta.json")
    return httpx.Response(recorded.status_code, headers=dict(recorded.headers), content=body)


class RecordingTransport(httpx.AsyncBaseTransport):
    """Records each URL. The handler picks the response."""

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


def _mark(moment: datetime, posted: set[tuple[int, int]]) -> dict[str, str]:
    """Every candidate is missing, except clocks in ``posted``, which are stored.

    A file after ``moment`` is not a candidate. Callers that want one in
    ``known`` add it themselves.
    """
    known: dict[str, str] = {}
    for slot in candidate_slots(moment):
        local = slot.instant.astimezone(ET)
        if (local.hour, local.minute) in posted and local.date() == moment.astimezone(ET).date():
            known[slot.url] = "stored"
        else:
            known[slot.url] = "missing"
    return known


async def _prepare(conn: asyncpg.Connection, games: list[tuple]) -> None:
    """Migrations and synthetic games. The rows are not from a feed."""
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


def _store(tmp_path: Path) -> LocalInjuryReportStore:
    return LocalInjuryReportStore(tmp_path / "pdfs")


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------


def test_gate_accepts_2020_21_and_refuses_2019_20() -> None:
    """2020-21 is in scope. 2019-20 is still refused. The default seasons stay put."""
    assert parse_season_start_year("2020-21") == 2020
    assert parse_season_start_year("2020") == 2020
    assert injury_season_list(["2020-21"], [], []) == [2020]
    assert injury_season_list(None, [], []) == [2024, 2025]
    with pytest.raises(ValueError, match="before 2020-21"):
        parse_season_start_year("2019-20")
    with pytest.raises(ValueError, match="before 2020-21"):
        injury_season_list(["2019-20"], [], [])


def test_fetch_flag_stays_off() -> None:
    """This ticket does not turn on CDN fetches from the scheduler."""
    assert Settings.model_fields["injury_pdf_fetch_enabled"].default is False


# ---------------------------------------------------------------------------
# Pure resolver
# ---------------------------------------------------------------------------


def test_choose_newest_stored_file_at_or_before_t() -> None:
    """Exact slot missing. Two earlier PDFs. The newer one is the choice."""
    moment = datetime(2024, 11, 14, 16, 0, tzinfo=ET)
    exact = report_slot(moment)
    known = {slot.url: "missing" for slot in candidate_slots(moment)}
    newer = report_slot(exact.instant.astimezone(UTC) - timedelta(hours=1))
    older = report_slot(exact.instant.astimezone(UTC) - timedelta(hours=3))
    known[newer.url] = "stored"
    known[older.url] = "stored"
    choice = choose_posted_report(moment, known)
    assert choice.kind == "use"
    assert choice.exact == exact
    assert choice.chosen == newer
    assert choice.report_at == newer.instant
    assert choice.report_at is not None
    assert choice.report_at.astimezone(UTC) <= moment.astimezone(UTC)


def test_later_file_only_is_a_miss() -> None:
    """A PDF posted after T is not a candidate, even when it is the only stored file."""
    moment = datetime(2024, 6, 1, 16, 0, tzinfo=ET)
    later = report_slot(moment.astimezone(UTC) + timedelta(hours=3))
    known = {slot.url: "missing" for slot in candidate_slots(moment)}
    known[later.url] = "stored"
    choice = choose_posted_report(moment, known)
    assert choice.kind == "miss"
    assert choice.chosen is None
    assert choice.report_at is None
    assert later.url not in {slot.url for slot in candidate_slots(moment)}
    assert all(
        slot.instant.astimezone(UTC) <= moment.astimezone(UTC) for slot in candidate_slots(moment)
    )


def test_exact_slot_wins_when_it_is_stored() -> None:
    """A stored exact file is the choice. An earlier stored file is not used."""
    moment = datetime(2024, 11, 14, 19, 0, tzinfo=ET)
    exact = report_slot(moment)
    earlier = report_slot(exact.instant.astimezone(UTC) - timedelta(hours=2))
    choice = choose_posted_report(
        moment,
        {exact.url: "stored", earlier.url: "stored"},
    )
    assert choice.kind == "use"
    assert choice.chosen == exact
    assert choice.probe is None


def test_window_exhaustion_is_a_miss_and_stops() -> None:
    """Every slot inside 24 hours is missing. The next older slot is outside."""
    moment = datetime(2024, 11, 15, 16, 0, tzinfo=ET)
    slots = candidate_slots(moment)
    floor = moment.astimezone(UTC) - FALLBACK_WINDOW
    assert FALLBACK_WINDOW == timedelta(hours=24)
    assert slots[0] == report_slot(moment)
    assert all(slot.instant.astimezone(UTC) <= moment.astimezone(UTC) for slot in slots)
    assert all(slot.instant.astimezone(UTC) >= floor for slot in slots)
    outside = report_slot(slots[-1].instant.astimezone(UTC) - timedelta(microseconds=1))
    assert outside.instant.astimezone(UTC) < floor
    assert outside.url not in {slot.url for slot in slots}
    known = {slot.url: "missing" for slot in slots}
    known[outside.url] = "stored"
    choice = choose_posted_report(moment, known)
    assert choice.kind == "miss"
    assert choice.chosen is None


def test_2020_21_three_a_day_picks_the_latest_posted_time() -> None:
    """2020-21 posts at 1:30, 5:30, and 8:30 PM. T at 7:00 PM uses 5:30, not 8:30."""
    moment = datetime(2020, 12, 22, 19, 0, tzinfo=ET)
    known = _mark(moment, {(13, 30), (17, 30), (20, 30)})
    later = report_slot(datetime(2020, 12, 22, 20, 30, tzinfo=ET))
    known[later.url] = "stored"
    choice = choose_posted_report(moment, known)
    assert choice.kind == "use"
    assert choice.chosen is not None
    assert choice.chosen.filename.endswith("_05PM.pdf")
    picked = choice.chosen.instant.astimezone(ET)
    assert (picked.hour, picked.minute) == (17, 30)
    assert picked.astimezone(UTC) <= moment.astimezone(UTC)


def test_opening_night_skips_missing_11am_and_1pm() -> None:
    """2023-10-24 1:30 PM is missing, and so is 11:30 AM. 10:30 AM is the newest file."""
    moment = datetime(2023, 10, 24, 13, 30, tzinfo=ET)
    known = _mark(moment, {(10, 30)})
    after = report_slot(datetime(2023, 10, 24, 14, 30, tzinfo=ET))
    known[after.url] = "stored"
    choice = choose_posted_report(moment, known)
    assert choice.kind == "use"
    assert choice.chosen is not None
    assert choice.chosen.filename.endswith("Injury-Report_2023-10-24_10AM.pdf")
    assert choice.report_at is not None
    assert choice.report_at.astimezone(UTC) <= moment.astimezone(UTC)
    names = {slot.filename for slot in candidate_slots(moment)}
    assert "Injury-Report_2023-10-24_01PM.pdf" in names
    assert "Injury-Report_2023-10-24_11AM.pdf" in names
    assert after.filename not in names


def test_unknown_exact_slot_is_probed_before_an_earlier_file() -> None:
    """The resolver does not skip ahead to an older stored file."""
    moment = datetime(2024, 1, 2, 18, 0, tzinfo=ET)
    exact = report_slot(moment)
    earlier = report_slot(exact.instant.astimezone(UTC) - timedelta(hours=2))
    choice = choose_posted_report(moment, {earlier.url: "stored"})
    assert choice.kind == "probe"
    assert choice.probe == exact
    assert choice.chosen is None


# ---------------------------------------------------------------------------
# Backfill walk
# ---------------------------------------------------------------------------


def _tip(local: datetime) -> datetime:
    """Aware Eastern tip as UTC, which is what ``games.datetime_utc`` stores."""
    return local.astimezone(UTC)


@pytest.mark.asyncio
async def test_backfill_uses_fallback_and_keeps_the_exact_403(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """The exact name 403s. The newest earlier PDF is stored. The row time is that PDF."""
    moment = datetime(2024, 11, 14, 16, 0, tzinfo=ET)
    tip = _tip(moment.astimezone(UTC) + timedelta(hours=3))
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 14), tip, False)])
    exact = report_slot(decision_time(tip))
    newer = report_slot(exact.instant.astimezone(UTC) - timedelta(hours=1))
    older = report_slot(exact.instant.astimezone(UTC) - timedelta(hours=3))
    after = report_slot(moment.astimezone(UTC) + timedelta(hours=2))
    bodies = {
        newer.filename: _pdf(_title(newer.instant)),
        older.filename: _pdf(_title(older.instant)),
        after.filename: _pdf(_title(after.instant)),
    }
    clock = FakeClock()
    client, transport = _client(_by_name(bodies), clock)
    store = _store(tmp_path)
    report = await run_injury_season(
        scratch_conn,
        season=2024,
        store=store,
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=False,
    )
    assert report.found == 1
    assert report.missing == 0
    assert report.paused is False
    assert exact.url in transport.urls
    assert newer.url in transport.urls
    assert older.url not in transport.urls
    assert after.url not in transport.urls
    assert isinstance(store.get(exact.url), Missing)
    assert isinstance(store.get(newer.url), Stored)
    stamps = await scratch_conn.fetch("SELECT report_at FROM nba_injury_report_rows")
    assert stamps
    assert {row["report_at"] for row in stamps} == {newer.instant.astimezone(UTC)}
    assert PLAYER.split(",")[0] not in report.fetched_urls.__repr__()


@pytest.mark.asyncio
async def test_backfill_never_fetches_a_file_after_t(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """The only PDF is after T. The walk records a miss and does not request it."""
    moment = datetime(2024, 6, 1, 16, 0, tzinfo=ET)
    tip = _tip(moment.astimezone(UTC) + timedelta(hours=3))
    await _prepare(scratch_conn, [(1, 2024, date(2024, 6, 1), tip, False)])
    later = report_slot(moment.astimezone(UTC) + timedelta(hours=2))
    clock = FakeClock()
    client, transport = _client(_by_name({later.filename: _pdf(_title(later.instant))}), clock)
    store = _store(tmp_path)
    report = await run_injury_season(
        scratch_conn,
        season=2024,
        store=store,
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=False,
    )
    assert report.missing == 1
    assert report.found == 0
    assert later.url not in transport.urls
    assert isinstance(store.get(report_slot(moment).url), Missing)
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == 0


@pytest.mark.asyncio
async def test_exact_file_is_the_only_request_when_it_exists(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """A present exact file does not open earlier names."""
    moment = datetime(2024, 11, 14, 19, 0, tzinfo=ET)
    tip = _tip(moment.astimezone(UTC) + timedelta(hours=3))
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 14), tip, False)])
    exact = report_slot(decision_time(tip))
    earlier = report_slot(exact.instant.astimezone(UTC) - timedelta(hours=2))
    bodies = {
        exact.filename: _pdf(_title(exact.instant)),
        earlier.filename: _pdf(_title(earlier.instant)),
    }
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
    assert transport.urls == [exact.url]
    assert report.found == 1
    assert report.requests_made == 1
    stamps = await scratch_conn.fetch("SELECT report_at FROM nba_injury_report_rows")
    assert {row["report_at"] for row in stamps} == {exact.instant.astimezone(UTC)}


@pytest.mark.asyncio
async def test_window_exhaustion_records_a_miss(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """A 24-hour run of 403s is a miss. The slot just outside the window is not requested."""
    moment = datetime(2024, 11, 15, 16, 0, tzinfo=ET)
    tip = _tip(moment.astimezone(UTC) + timedelta(hours=3))
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 15), tip, False)])
    slots = candidate_slots(moment)
    outside = report_slot(slots[-1].instant.astimezone(UTC) - timedelta(microseconds=1))
    clock = FakeClock()
    client, transport = _client(_by_name({}), clock)
    store = _store(tmp_path)
    report = await run_injury_season(
        scratch_conn,
        season=2024,
        store=store,
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=False,
    )
    assert report.missing == 1
    assert report.found == 0
    requested = set(transport.urls)
    assert {slot.url for slot in slots} == requested
    assert outside.url not in requested
    assert isinstance(store.get(slots[0].url), Missing)
    gaps = [later - earlier for earlier, later in zip(transport.times, transport.times[1:])]
    assert gaps
    assert all(gap >= 1.0 for gap in gaps)


@pytest.mark.asyncio
async def test_2020_21_three_a_day_schedule(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """One tip uses 5:30 PM because 6:30 is missing. A later tip uses the real 8:30 file."""
    early_tip = _tip(datetime(2020, 12, 22, 22, 0, tzinfo=ET))
    late_tip = _tip(datetime(2020, 12, 22, 23, 30, tzinfo=ET))
    await _prepare(
        scratch_conn,
        [
            (1, 2020, date(2020, 12, 22), early_tip, False),
            (2, 2020, date(2020, 12, 22), late_tip, False),
        ],
    )
    early_t = decision_time(early_tip)
    late_exact = report_slot(decision_time(late_tip))
    five = report_slot(datetime(2020, 12, 22, 17, 30, tzinfo=ET))
    one = report_slot(datetime(2020, 12, 22, 13, 30, tzinfo=ET))
    eight = report_slot(datetime(2020, 12, 22, 20, 30, tzinfo=ET))
    assert late_exact == eight
    bodies = {
        five.filename: _pdf(_title(five.instant)),
        one.filename: _pdf(_title(one.instant)),
        eight.filename: _pdf(_title(eight.instant)),
    }
    clock = FakeClock()
    client, transport = _client(_by_name(bodies), clock)
    report = await run_injury_season(
        scratch_conn,
        season=2020,
        store=_store(tmp_path),
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=False,
    )
    assert report.found == 2
    assert report.missing == 0
    assert five.url in transport.urls
    assert eight.url in transport.urls
    assert one.url not in transport.urls
    assert report_slot(early_t).url in transport.urls
    stamps = await scratch_conn.fetch("SELECT DISTINCT report_at FROM nba_injury_report_rows")
    assert {row["report_at"] for row in stamps} == {
        five.instant.astimezone(UTC),
        eight.instant.astimezone(UTC),
    }


@pytest.mark.asyncio
async def test_opening_night_2023_10_24(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """11:30 AM and 1:30 PM are missing. The backfill uses 10:30 AM and skips 2:30 PM."""
    moment = datetime(2023, 10, 24, 13, 30, tzinfo=ET)
    tip = _tip(moment.astimezone(UTC) + timedelta(hours=3))
    await _prepare(scratch_conn, [(1, 2023, date(2023, 10, 24), tip, False)])
    ten = report_slot(datetime(2023, 10, 24, 10, 30, tzinfo=ET))
    after = report_slot(datetime(2023, 10, 24, 14, 30, tzinfo=ET))
    clock = FakeClock()
    client, transport = _client(
        _by_name({ten.filename: _pdf(_title(ten.instant)), after.filename: _pdf(_title(after.instant))}),
        clock,
    )
    store = _store(tmp_path)
    report = await run_injury_season(
        scratch_conn,
        season=2023,
        store=store,
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=False,
    )
    assert report.found == 1
    assert report.missing == 0
    assert ten.url in transport.urls
    assert after.url not in transport.urls
    assert "Injury-Report_2023-10-24_01PM.pdf" in {url.rsplit("/", 1)[-1] for url in transport.urls}
    assert "Injury-Report_2023-10-24_11AM.pdf" in {url.rsplit("/", 1)[-1] for url in transport.urls}
    assert isinstance(store.get(report_slot(moment).url), Missing)
    stamps = await scratch_conn.fetch("SELECT report_at FROM nba_injury_report_rows")
    assert {row["report_at"] for row in stamps} == {ten.instant.astimezone(UTC)}


@pytest.mark.asyncio
async def test_fallback_rerun_is_idempotent(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """A second walk writes no rows and does not download a stored file or a recorded 403 again."""
    moment = datetime(2024, 11, 14, 16, 0, tzinfo=ET)
    tip = _tip(moment.astimezone(UTC) + timedelta(hours=3))
    await _prepare(scratch_conn, [(1, 2024, date(2024, 11, 14), tip, False)])
    exact = report_slot(decision_time(tip))
    chosen = report_slot(exact.instant.astimezone(UTC) - timedelta(hours=2))
    bodies = {chosen.filename: _pdf(_title(chosen.instant))}
    clock = FakeClock()
    client, transport = _client(_by_name(bodies), clock)
    store = _store(tmp_path)
    kwargs = dict(
        season=2024,
        store=store,
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
    )
    first = await run_injury_season(scratch_conn, restart=False, **kwargs)
    rows_after = await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows")
    assert first.rows_written == rows_after
    assert first.requests_made == len(transport.urls) > 1
    assert isinstance(store.get(exact.url), Missing)
    assert isinstance(store.get(chosen.url), Stored)
    urls_after_first = list(transport.urls)

    second = await run_injury_season(scratch_conn, restart=False, **kwargs)
    assert second.requests_made == 0
    assert second.rows_written == 0
    assert transport.urls == urls_after_first
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == rows_after

    third = await run_injury_season(scratch_conn, restart=True, **kwargs)
    assert third.requests_made == 0
    assert third.rows_written == 0
    assert transport.urls == urls_after_first
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == rows_after


@pytest.mark.asyncio
async def test_fallback_pdf_rows_are_name_matched(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """A PDF chosen by the fallback is matched the same way as an exact file.

    The player, the team, and the PDF are synthetic. The exact slot is a
    recorded 403. The row stores the catalog id and a match method.
    """
    moment = datetime(2024, 11, 14, 16, 0, tzinfo=ET)
    tip = _tip(moment.astimezone(UTC) + timedelta(hours=3))
    await upgrade(scratch_conn)
    await scratch_conn.execute(
        """
        INSERT INTO seasons (league, season_start_year, label)
        VALUES ('nba', 2024, '2024-25');
        INSERT INTO teams (league, bdl_team_id, abbreviation, full_name) VALUES
            ('nba', 2, 'BOS', 'Boston Celtics'),
            ('nba', 20, 'NYK', 'New York Knicks');
        INSERT INTO players (
            league, bdl_player_id, first_name, last_name, display_name
        ) VALUES (
            'nba', 88011, 'Quinn', 'Zzample', 'Quinn Zzample'
        );
        """
    )
    await scratch_conn.execute(
        """
        INSERT INTO games (
            league, bdl_game_id, season, date, datetime_utc, status_state,
            season_type, home_team_id, visitor_team_id
        ) VALUES (
            'nba', 801, 2024, '2024-11-14', $1, 'scheduled',
            'regular_season', 20, 2
        )
        """,
        tip,
    )
    await scratch_conn.execute(
        """
        INSERT INTO player_game_stats (
            league, bdl_stat_id, bdl_game_id, bdl_player_id, bdl_team_id,
            season, date, dnp
        ) VALUES (
            'nba', 9101, 801, 88011, 2, 2024, '2024-11-14', true
        )
        """
    )
    exact = report_slot(decision_time(tip))
    chosen = report_slot(exact.instant.astimezone(UTC) - timedelta(hours=1))
    body = _layout_b(
        f"Injury Report: {_title(chosen.instant)}",
        [
            _b_line(
                game_date="11/14/2024",
                player="Zzample, Quinn",
                status="Out",
                reason="Rest",
            )
        ],
    )
    clock = FakeClock()
    client, transport = _client(_by_name({chosen.filename: body}), clock)
    store = _store(tmp_path)
    report = await run_injury_season(
        scratch_conn,
        season=2024,
        store=store,
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=False,
    )
    assert report.found == 1
    assert report.missing == 0
    assert exact.url in transport.urls
    assert chosen.url in transport.urls
    assert isinstance(store.get(exact.url), Missing)
    assert isinstance(store.get(chosen.url), Stored)
    row = await scratch_conn.fetchrow(
        """
        SELECT bdl_player_id, match_method
        FROM nba_injury_report_rows
        WHERE player_raw = $1
        """,
        "Zzample, Quinn",
    )
    assert row is not None
    assert row["bdl_player_id"] == 88011
    assert row["match_method"] == "exact_team_season"


def test_old_done_marker_without_slot_lines_is_still_finished(tmp_path: Path) -> None:
    """A marker written before slot lines existed is still a finished date."""
    from app.backfill.injury_reports import _is_done, _read_done

    day = date(2024, 11, 14)
    path = tmp_path / "_checkpoints" / "injury_reports" / "2024" / f"{day.isoformat()}.done"
    path.parent.mkdir(parents=True)
    path.write_text(
        "season=2024\ndate=2024-11-14\ngames=1\nfound=1\nmissing=0\nfailed=0\n",
        encoding="utf-8",
    )
    assert _is_done(tmp_path, 2024, day) is True
    note = _read_done(tmp_path, 2024, day)
    assert note is not None
    assert note.slots == ()


def test_a_capped_walk_is_not_a_finished_miss() -> None:
    """Hitting the step cap is not the same as every file in the window being missing."""
    from app.backfill.injury_reports import DatePlan, _settled
    from app.services.injury_report_slots import PostedChoice

    slot = report_slot(datetime(2026, 6, 1, 18, 0, tzinfo=ET))
    missing = Missing(
        tag="missing",
        url=slot.url,
        status=403,
        checked_at="",
        sidecar_path=Path("sidecar"),
        from_cache=False,
    )
    plan = DatePlan(date(2026, 6, 1), (), (slot,))
    capped = PostedChoice(
        kind="miss", exact=slot, chosen=None, report_at=None, probe=None, truncated=True
    )
    assert _settled(plan, {slot.url: missing}, {slot.url: capped}) is False
    finished = PostedChoice(
        kind="miss", exact=slot, chosen=None, report_at=None, probe=None, truncated=False
    )
    assert _settled(plan, {slot.url: missing}, {slot.url: finished}) is True


@pytest.mark.asyncio
async def test_a_title_after_t_is_not_ingested(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """The file name is before T. The clock printed on the page is after T.

    That page is not inserted, and the date is not marked done.
    """
    moment = datetime(2024, 11, 14, 16, 0, tzinfo=ET)
    tip = _tip(moment.astimezone(UTC) + timedelta(hours=3))
    await _prepare(scratch_conn, [(41, 2024, date(2024, 11, 14), tip, False)])
    exact = report_slot(decision_time(tip))
    chosen = report_slot(exact.instant.astimezone(UTC) - timedelta(hours=1))
    body = _pdf(_title(moment.astimezone(UTC) + timedelta(hours=2)))
    clock = FakeClock()
    client, _transport = _client(_by_name({chosen.filename: body}), clock)
    store = _store(tmp_path)
    report = await run_injury_season(
        scratch_conn,
        season=2024,
        store=store,
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=False,
    )
    assert report.rows_written == 0
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == 0
    marker = store.root / "_checkpoints" / "injury_reports" / "2024" / "2024-11-14.done"
    assert not marker.is_file()


@pytest.mark.asyncio
async def test_a_fallback_block_does_not_stop_the_next_date(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """An HTML 403 on one date's earlier name leaves that date open and still fetches the next date."""
    first = datetime(2024, 11, 14, 16, 0, tzinfo=ET)
    second = datetime(2024, 11, 15, 16, 0, tzinfo=ET)
    first_tip = _tip(first.astimezone(UTC) + timedelta(hours=3))
    second_tip = _tip(second.astimezone(UTC) + timedelta(hours=3))
    await _prepare(
        scratch_conn,
        [
            (51, 2024, date(2024, 11, 14), first_tip, False),
            (52, 2024, date(2024, 11, 15), second_tip, False),
        ],
    )
    blocked = report_slot(decision_time(first_tip))
    probe = report_slot(blocked.instant.astimezone(UTC) - timedelta(microseconds=1))
    later = report_slot(decision_time(second_tip))

    def handler(request: httpx.Request) -> httpx.Response:
        name = str(request.url).rsplit("/", 1)[-1]
        if name == probe.filename:
            return _cdn("html_403.meta.json")
        if name == later.filename:
            return _pdf_response(_pdf(_title(later.instant)))
        return _cdn("missing.meta.json")

    clock = FakeClock()
    client, transport = _client(handler, clock)
    store = _store(tmp_path)
    report = await run_injury_season(
        scratch_conn,
        season=2024,
        store=store,
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=False,
    )
    assert report.paused is True
    assert report.pause_blocks_run is False
    assert later.url in transport.urls
    assert store.get(probe.url) is None
    assert isinstance(store.get(blocked.url), Missing)
    root = store.root / "_checkpoints" / "injury_reports" / "2024"
    assert not (root / "2024-11-14.done").is_file()
    assert (root / "2024-11-15.done").is_file()
