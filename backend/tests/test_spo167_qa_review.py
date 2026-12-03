"""QA probes for SPO-167 (PR 152).

These tests do not call the NBA CDN. HTTP responses are loaded from
``tests/fixtures/nba_injury_cdn`` through ``_cdn``. PDF bytes are drawn
with reportlab. Player names are made up.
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

from app.backfill.injury_reports import injury_season_list, resolve_posted_report, run_injury_season
from app.migrations.runner import upgrade
from app.services.injury_report_fetcher import FakeClock
from app.services.injury_report_slots import (
    FALLBACK_WINDOW,
    SlotKey,
    candidate_slots,
    choose_posted_report,
    decision_time,
    parse_season_start_year,
    report_slot,
    slots_for_tips,
)
from app.services.injury_report_store import LocalInjuryReportStore
from app.services.injury_report_types import Missing, Stored

ET = ZoneInfo("America/New_York")
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "nba_injury_cdn"
PLAYER = "Zzample, Quinn"
OTHER = "Zzample, Riley"

DATE_X = 40
TIME_X = 140
MATCH_X = 250
TEAM_X = 370
PLAYER_X = 560
STATUS_X = 760
REASON_X = 900


def _pdf(title: str, players: tuple[str, ...] = (PLAYER,)) -> bytes:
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
    for index, name in enumerate(players):
        row_y = 500 - (index * 30)
        pdf.drawString(DATE_X, row_y, "12/22/2020")
        pdf.drawString(TIME_X, row_y, "07:00 (ET)")
        pdf.drawString(MATCH_X, row_y, "AAA@BBB")
        pdf.drawString(TEAM_X, row_y, "Sample Foxes")
        pdf.drawString(PLAYER_X, row_y, name)
        pdf.drawString(STATUS_X, row_y, "Out")
        pdf.drawString(REASON_X, row_y, "Rest")
    pdf.save()
    return buffer.getvalue()


def _title(moment: datetime) -> str:
    """Title clock for ``moment``. The page minute is the slot minute."""
    local = moment.astimezone(ET)
    hour = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    return f"{local.month:02d}/{local.day:02d}/{local.year % 100:02d} {hour}:{local.minute:02d} {suffix}"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _cdn(meta_name: str) -> httpx.Response:
    """One CDN response from ``fixtures/nba_injury_cdn``. Status and headers come from the file."""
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


def _tip(local: datetime) -> datetime:
    """Aware Eastern tip as UTC, which is what ``games.datetime_utc`` stores."""
    return local.astimezone(UTC)


def _utc_walk(moment: datetime) -> tuple[SlotKey, ...]:
    """Every in-window slot, newest first, stepping in UTC so a DST gap cannot jump forward."""
    moment_utc = moment.astimezone(UTC)
    floor = moment_utc - FALLBACK_WINDOW
    found: list[SlotKey] = []
    seen: set[str] = set()
    cursor = moment_utc
    for _ in range(24 * 60 + 8):
        slot = report_slot(cursor)
        slot_utc = slot.instant.astimezone(UTC)
        if slot_utc > moment_utc:
            cursor -= timedelta(minutes=1)
            continue
        if slot_utc < floor:
            break
        if slot.url not in seen:
            seen.add(slot.url)
            found.append(slot)
        cursor = slot_utc - timedelta(microseconds=1)
    return tuple(found)


def _bounds(moment: datetime, slots: tuple[SlotKey, ...]) -> None:
    floor = moment.astimezone(UTC) - FALLBACK_WINDOW
    for slot in slots:
        utc = slot.instant.astimezone(UTC)
        assert utc <= moment.astimezone(UTC)
        assert utc >= floor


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


def _done_file(store: LocalInjuryReportStore, season: int, game_date: date) -> Path:
    return (
        store.root
        / "_checkpoints"
        / "injury_reports"
        / str(season)
        / f"{game_date.isoformat()}.done"
    )


# ---------------------------------------------------------------------------
# Gate, defaults, legacy exact files
# ---------------------------------------------------------------------------


def test_gate_rejects_the_2019_20_bubble_and_keeps_defaults() -> None:
    """2020 is 2020-21. 2019 and 2019-20 stay out. Naming no season still means 2024 and 2025."""
    assert EARLIEST_YEAR() == 2020
    assert parse_season_start_year("2020") == 2020
    assert parse_season_start_year("2020-21") == 2020
    assert parse_season_start_year("2020-2021") == 2020
    assert injury_season_list(None, [], []) == [2024, 2025]
    assert injury_season_list(["2024-25", "2025"], [], []) == [2024, 2025]
    for label in ("2019", "2019-20", "2019-2020", "1999-00"):
        with pytest.raises(ValueError, match="before 2020-21"):
            parse_season_start_year(label)
    with pytest.raises(ValueError, match="before 2020-21"):
        injury_season_list(["2019-20"], [], [])


def EARLIEST_YEAR() -> int:
    """The one season gate. Named this way so a test can show the constant is 2020."""
    from app.services.injury_report_slots import EARLIEST_SEASON_START_YEAR

    return EARLIEST_SEASON_START_YEAR


def test_legacy_fetch_script_asks_for_the_exact_file_only() -> None:
    """``fetch_injury_reports`` backfill still plans with ``slots_for_tips``, not the 24-hour walk."""
    script = Path(__file__).resolve().parents[1] / "scripts" / "fetch_injury_reports.py"
    source = script.read_text(encoding="utf-8")
    assert "slots_for_tips" in source
    assert "candidate_slots" not in source
    assert "resolve_posted_report" not in source
    tip = datetime(2020, 12, 22, 22, 0, tzinfo=ET)
    exact = report_slot(decision_time(tip))
    assert slots_for_tips([tip]) == [exact]
    assert len(candidate_slots(decision_time(tip))) > 1
    assert decision_time(tip) == tip.astimezone(UTC) - timedelta(hours=3)


# ---------------------------------------------------------------------------
# candidate_slots: boundaries, cadences, DST, cap
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "moment",
    [
        datetime(2024, 11, 14, 16, 30, tzinfo=ET),
        datetime(2024, 11, 14, 16, 7, tzinfo=ET),
        datetime(2024, 11, 14, 0, 0, tzinfo=ET),
        datetime(2024, 11, 14, 0, 0, 1, tzinfo=ET),
        datetime(2025, 12, 23, 16, 0, tzinfo=ET),
        datetime(2025, 12, 23, 16, 7, 30, tzinfo=ET),
        datetime(2025, 12, 23, 16, 0, 0, 1, tzinfo=ET),
        datetime(2025, 12, 23, 0, 0, tzinfo=ET),
        datetime(2025, 12, 23, 0, 0, 1, tzinfo=ET),
        datetime(2025, 12, 22, 9, 15, tzinfo=ET),
        datetime(2024, 3, 10, 12, 0, tzinfo=ET),
        datetime(2024, 3, 10, 3, 30, tzinfo=ET),
        datetime(2024, 11, 3, 12, 0, tzinfo=ET),
        datetime(2024, 11, 3, 2, 0, tzinfo=ET),
        datetime(2024, 11, 3, 1, 30, tzinfo=ET),
        datetime(2026, 11, 1, 12, 0, tzinfo=ET),
        datetime(2026, 11, 1, 1, 30, fold=0, tzinfo=ET),
        datetime(2024, 11, 3, 1, 30, fold=1, tzinfo=ET),
        datetime(2026, 3, 8, 3, 0, tzinfo=ET),
        datetime(2026, 1, 15, 18, 0, tzinfo=UTC),
    ],
)
def test_candidates_match_the_utc_walk_and_stay_inside_the_window(moment: datetime) -> None:
    """No candidate is after T or older than T-24h, and the list is the full window.

    Hour files step 60 minutes and land on :30. Minute files step 15 minutes.
    Fall-back repeats a wall clock, but both copies share one filename, so the
    walk must continue to the previous evening instead of stopping on that name.
    """
    slots = candidate_slots(moment)
    assert [slot.url for slot in slots] == [slot.url for slot in _utc_walk(moment)]
    _bounds(moment, slots)
    assert slots[0] == report_slot(moment)
    assert len(slots) <= 98
    assert FALLBACK_WINDOW == timedelta(hours=24)


def test_hour_era_steps_sixty_minutes_and_minute_era_steps_fifteen() -> None:
    """Before the cutover the only publish mark is :30. After it, the marks are quarter hours.

    There is no separate :00-and-:30 filename cadence. An hour file named ``04PM``
    is the 3:30 report, not a 4:00 file and not a second file 30 minutes later.
    """
    hour_t = datetime(2024, 11, 14, 16, 10, tzinfo=ET)
    hour_slots = candidate_slots(hour_t)
    hour_steps = {
        (hour_slots[index].instant - hour_slots[index + 1].instant).total_seconds()
        for index in range(len(hour_slots) - 1)
    }
    assert hour_steps == {3600}
    assert all(slot.instant.astimezone(ET).minute == 30 for slot in hour_slots)
    assert report_slot(hour_t).filename == "Injury-Report_2024-11-14_03PM.pdf"

    minute_t = datetime(2026, 1, 15, 16, 10, tzinfo=ET)
    minute_slots = candidate_slots(minute_t)
    minute_steps = {
        round((minute_slots[index].instant - minute_slots[index + 1].instant).total_seconds())
        for index in range(len(minute_slots) - 1)
    }
    assert minute_steps == {900}
    assert report_slot(datetime(2026, 1, 15, 16, 0, tzinfo=ET)).filename.endswith("03_45PM.pdf")
    on_boundary = report_slot(datetime(2024, 11, 14, 16, 30, tzinfo=ET))
    assert on_boundary.filename == "Injury-Report_2024-11-14_04PM.pdf"
    assert on_boundary.instant.astimezone(ET).hour == 16


def test_naive_decision_time_is_refused_and_utc_matches_eastern() -> None:
    """A naive clock is refused. The same instant in UTC and Eastern builds one list."""
    with pytest.raises(ValueError):
        candidate_slots(datetime(2024, 11, 14, 16, 0))
    with pytest.raises(ValueError):
        choose_posted_report(datetime(2024, 11, 14, 16, 0), {})
    local = datetime(2024, 11, 14, 16, 7, tzinfo=ET)
    assert [slot.url for slot in candidate_slots(local)] == [
        slot.url for slot in candidate_slots(local.astimezone(UTC))
    ]


def test_spring_forward_jump_is_not_kept_when_it_lands_after_t() -> None:
    """At 3:10 AM on a spring-forward morning the 1µs step from 3:00 jumps forward.

    The slot that jump names is 3:45 AM, which is after T. It must not become a candidate.
    """
    moment = datetime(2026, 3, 8, 3, 10, tzinfo=ET)
    slots = candidate_slots(moment)
    _bounds(moment, slots)
    names = {slot.filename for slot in slots}
    # The jumped 3:45 on this morning is after T. Yesterday's 3:45 is still
    # inside the 24-hour window, so the check is this morning's filename.
    assert "Injury-Report_2026-03-08_03_45AM.pdf" not in names


def test_spring_forward_minute_era_still_reaches_the_previous_evening() -> None:
    """Noon on 2026-03-08 is after the 15-minute cutover and after the 2 AM gap.

    The previous evening is inside 24 hours and was already posted. The walk has to
    include it. Stopping at 3:00 AM because the next step repeats a seen name is a miss.
    """
    moment = datetime(2026, 3, 8, 12, 0, tzinfo=ET)
    names = {slot.filename for slot in candidate_slots(moment)}
    expected = {slot.filename for slot in _utc_walk(moment)}
    assert "Injury-Report_2026-03-08_01_45AM.pdf" in names
    assert "Injury-Report_2026-03-07_11_45PM.pdf" in names
    assert names == expected


def test_cap_of_97_covers_a_real_fifteen_minute_day() -> None:
    """24 hours at a 15-minute cadence is at most 96 files. The 97-step loop can list them all."""
    moment = datetime(2026, 1, 15, 18, 0, 0, 1, tzinfo=ET)
    slots = candidate_slots(moment)
    walked = _utc_walk(moment)
    assert [slot.url for slot in slots] == [slot.url for slot in walked]
    assert 1 <= len(slots) <= 96
    floor = moment.astimezone(UTC) - FALLBACK_WINDOW
    outside = report_slot(slots[-1].instant.astimezone(UTC) - timedelta(microseconds=1))
    assert outside.instant.astimezone(UTC) < floor


def test_hitting_the_97_cap_returns_a_miss_and_drops_the_rest_of_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If each step were one minute, 97 iterations would stop after about 96 minutes.

    The function returns that short tuple. It does not raise. A stored file still
    inside 24 hours is then a miss, so a caller can mark the day done.
    """
    moment = datetime(2026, 6, 1, 18, 0, tzinfo=ET)

    def one_minute(when: datetime) -> SlotKey:
        utc = when.astimezone(UTC).replace(second=0, microsecond=0)
        stamp = utc.strftime("%Y%m%d%H%M")
        filename = f"Injury-Report_{stamp}.pdf"
        return SlotKey(
            instant=utc.astimezone(ET),
            format_name="minute",
            filename=filename,
            url=f"https://ak-static.cms.nba.com/referee/injury/{filename}",
        )

    monkeypatch.setattr("app.services.injury_report_slots.report_slot", one_minute)
    slots = candidate_slots(moment)
    assert len(slots) == 98
    _bounds(moment, slots)
    hidden = one_minute(moment.astimezone(UTC) - timedelta(hours=20))
    assert hidden.url not in {slot.url for slot in slots}
    known = {slot.url: "missing" for slot in slots}
    known[hidden.url] = "stored"
    choice = choose_posted_report(moment, known)
    assert choice.kind == "miss"
    assert choice.chosen is None


# ---------------------------------------------------------------------------
# Pure choice: cross-T cache, probe, and a previous game day
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_stops_on_none_and_does_not_reuse_a_later_t() -> None:
    """``None`` from fetch leaves the choice as probe. A stored file after T is not reused."""
    moment = datetime(2024, 11, 14, 16, 0, tzinfo=ET)
    later = report_slot(moment.astimezone(UTC) + timedelta(hours=2))
    seen: list[str] = []

    async def fetch(url: str) -> str | None:
        seen.append(url)
        return None

    known = {later.url: "stored"}
    choice = await resolve_posted_report(moment, known, fetch)
    assert choice.kind == "probe"
    assert choice.probe == report_slot(moment)
    assert choice.chosen is None
    assert seen == [report_slot(moment).url]
    assert later.url not in seen
    assert known == {later.url: "stored"}


@pytest.mark.asyncio
async def test_resolve_does_not_record_a_status_other_than_stored_or_missing() -> None:
    """A fetch result outside those two words stops the walk and leaves the URL unknown."""
    moment = datetime(2024, 11, 14, 16, 0, tzinfo=ET)
    exact = report_slot(moment)

    async def fetch(url: str) -> str | None:
        assert url == exact.url
        return "error"

    known: dict[str, str] = {}
    choice = await resolve_posted_report(moment, known, fetch)
    assert choice.kind == "probe"
    assert exact.url not in known


def test_previous_evening_is_used_only_when_nothing_newer_was_posted() -> None:
    """A 1 PM decision may use yesterday's 8:30 file when today has not posted yet.

    The same decision uses today's 10:30 file when that one is already stored.
    Yesterday's file is older, so it loses. A file after 1 PM is not a candidate.
    """
    moment = datetime(2020, 12, 23, 13, 0, tzinfo=ET)
    yesterday = report_slot(datetime(2020, 12, 22, 20, 30, tzinfo=ET))
    morning = report_slot(datetime(2020, 12, 23, 10, 30, tzinfo=ET))
    after = report_slot(datetime(2020, 12, 23, 14, 30, tzinfo=ET))
    only_yesterday = {slot.url: "missing" for slot in candidate_slots(moment)}
    only_yesterday[yesterday.url] = "stored"
    only_yesterday[after.url] = "stored"
    older = choose_posted_report(moment, only_yesterday)
    assert older.kind == "use"
    assert older.chosen == yesterday
    assert older.report_at is not None
    assert older.report_at.astimezone(UTC) <= moment.astimezone(UTC)
    both = dict(only_yesterday)
    both[morning.url] = "stored"
    newer = choose_posted_report(moment, both)
    assert newer.chosen == morning
    assert after.url not in {slot.url for slot in candidate_slots(moment)}


# ---------------------------------------------------------------------------
# Backfill: errors, idempotency, cross-T, spring-forward settled
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_five_hundred_and_timeout_do_not_mark_the_day_done(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """A 403 on the exact name plus a 500 on the next name does not finish the day.

    The exact 403 is recorded. The 500 is not. The second run probes that name again.
    """
    moment = datetime(2024, 11, 14, 16, 0, tzinfo=ET)
    tip = _tip(moment.astimezone(UTC) + timedelta(hours=3))
    game_date = date(2024, 11, 14)
    await _prepare(scratch_conn, [(1, 2024, game_date, tip, False)])
    exact = report_slot(decision_time(tip))
    probe = report_slot(exact.instant.astimezone(UTC) - timedelta(microseconds=1))

    async def once(meta_name: str | None, *, timeout: bool) -> tuple[int, bool]:
        clock = FakeClock()

        def handler(request: httpx.Request) -> httpx.Response:
            name = str(request.url).rsplit("/", 1)[-1]
            if timeout and name == probe.filename:
                raise httpx.ReadTimeout("timed out", request=request)
            if meta_name is not None and name == probe.filename:
                return _cdn(meta_name)
            return _cdn("missing.meta.json")

        client, transport = _client(handler, clock)
        store = _store(tmp_path / meta_name if meta_name else tmp_path / "timeout")
        kwargs = dict(
            season=2024,
            store=store,
            clock=clock,
            client=client,
            dry_run=False,
            no_fetch=False,
            restart=False,
        )
        first = await run_injury_season(scratch_conn, **kwargs)
        assert first.paused is True
        assert first.found == 0
        assert not _done_file(store, 2024, game_date).is_file()
        assert transport.urls[0] == exact.url
        assert probe.url in transport.urls
        assert transport.times[1] - transport.times[0] >= 1.0
        before = len(transport.urls)
        second = await run_injury_season(scratch_conn, **kwargs)
        assert second.paused is True
        assert second.requests_made > 0
        assert len(transport.urls) > before
        assert not _done_file(store, 2024, game_date).is_file()
        return first.requests_made, isinstance(store.get(exact.url), Missing)

    made, exact_missing = await once("text_plain.meta.json", timeout=False)
    assert made == 6
    assert exact_missing is True
    # The 500 responses are not a recorded miss, so the next run probes again.
    # A fresh database row would double-insert if the first run had written.
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == 0


@pytest.mark.asyncio
async def test_timeout_does_not_mark_the_day_done(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """Five timeouts pause the walk. The date has no done marker and no row."""
    moment = datetime(2024, 6, 2, 16, 0, tzinfo=ET)
    tip = _tip(moment.astimezone(UTC) + timedelta(hours=3))
    game_date = date(2024, 6, 2)
    await _prepare(scratch_conn, [(2, 2024, game_date, tip, False)])
    exact = report_slot(decision_time(tip))
    probe = report_slot(exact.instant.astimezone(UTC) - timedelta(microseconds=1))
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        name = str(request.url).rsplit("/", 1)[-1]
        if name == probe.filename:
            raise httpx.ReadTimeout("timed out", request=request)
        return _cdn("missing.meta.json")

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
    assert transport.urls.count(probe.url) == 5
    assert not _done_file(store, 2024, game_date).is_file()
    assert isinstance(store.get(exact.url), Missing)
    assert store.get(probe.url) is None


@pytest.mark.asyncio
async def test_html_403_pauses_and_is_not_a_recorded_miss(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """An HTML 403 is a block. The day is not done, and the probe is not stored as missing."""
    moment = datetime(2024, 6, 3, 16, 0, tzinfo=ET)
    tip = _tip(moment.astimezone(UTC) + timedelta(hours=3))
    game_date = date(2024, 6, 3)
    await _prepare(scratch_conn, [(3, 2024, game_date, tip, False)])
    exact = report_slot(decision_time(tip))
    probe = report_slot(exact.instant.astimezone(UTC) - timedelta(microseconds=1))
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        name = str(request.url).rsplit("/", 1)[-1]
        if name == probe.filename:
            return _cdn("html_403.meta.json")
        return _cdn("missing.meta.json")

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
    assert report.pause_reason is not None and "html" in report.pause_reason
    assert transport.urls.count(probe.url) == 1
    assert not _done_file(store, 2024, game_date).is_file()
    assert store.get(probe.url) is None
    assert isinstance(store.get(exact.url), Missing)


@pytest.mark.asyncio
async def test_cross_t_cache_does_not_apply_a_later_file_to_an_earlier_tip(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """The later tip is walked first because its filename sorts first.

    Its 12:30 file is then in the shared URL cache. The earlier tip's T is 11:00,
    so 12:30 is after that T and must not be the file that tip ingests.
    A second run adds no rows and makes no requests.
    """
    early_tip = _tip(datetime(2024, 11, 14, 14, 0, tzinfo=ET))
    late_tip = _tip(datetime(2024, 11, 14, 17, 0, tzinfo=ET))
    await _prepare(
        scratch_conn,
        [
            (11, 2024, date(2024, 11, 14), early_tip, False),
            (12, 2024, date(2024, 11, 14), late_tip, False),
        ],
    )
    early_t = decision_time(early_tip)
    late_t = decision_time(late_tip)
    assert early_t == datetime(2024, 11, 14, 11, 0, tzinfo=ET).astimezone(UTC)
    assert late_t == datetime(2024, 11, 14, 14, 0, tzinfo=ET).astimezone(UTC)
    nine = report_slot(datetime(2024, 11, 14, 9, 30, tzinfo=ET))
    noon = report_slot(datetime(2024, 11, 14, 12, 30, tzinfo=ET))
    assert report_slot(late_t).url < report_slot(early_t).url
    assert noon.instant.astimezone(UTC) > early_t
    assert noon.instant.astimezone(UTC) <= late_t
    bodies = {
        nine.filename: _pdf(_title(nine.instant), (PLAYER,)),
        noon.filename: _pdf(_title(noon.instant), (OTHER,)),
    }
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
        restart=False,
    )
    first = await run_injury_season(scratch_conn, **kwargs)
    assert first.paused is False
    assert first.found == 2
    assert transport.urls.count(noon.url) == 1
    assert nine.url in transport.urls
    stamps = await scratch_conn.fetch("SELECT report_at, player_raw FROM nba_injury_report_rows")
    by_player = {row["player_raw"]: row["report_at"] for row in stamps}
    assert by_player[PLAYER] == nine.instant.astimezone(UTC)
    assert by_player[OTHER] == noon.instant.astimezone(UTC)
    gaps = [later - earlier for earlier, later in zip(transport.times, transport.times[1:])]
    assert gaps and all(gap >= 1.0 for gap in gaps)
    rows_after = len(stamps)
    urls_after = list(transport.urls)
    second = await run_injury_season(scratch_conn, **kwargs)
    assert second.requests_made == 0
    assert second.rows_written == 0
    assert transport.urls == urls_after
    assert await scratch_conn.fetchval("SELECT count(*) FROM nba_injury_report_rows") == rows_after


@pytest.mark.asyncio
async def test_fallback_day_is_distinguishable_from_an_exact_hit(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """The done marker counts a found file either way. The exact URL stays a recorded 403.

    The row time is the earlier PDF, so a reader can tell the fallback from the exact slot.
    """
    moment = datetime(2024, 11, 16, 16, 0, tzinfo=ET)
    tip = _tip(moment.astimezone(UTC) + timedelta(hours=3))
    game_date = date(2024, 11, 16)
    await _prepare(scratch_conn, [(21, 2024, game_date, tip, False)])
    exact = report_slot(decision_time(tip))
    chosen = report_slot(exact.instant.astimezone(UTC) - timedelta(hours=2))
    clock = FakeClock()
    client, _transport = _client(
        _by_name({chosen.filename: _pdf(_title(chosen.instant))}),
        clock,
    )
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
    marker = _done_file(store, 2024, game_date)
    assert marker.is_file()
    text = marker.read_text(encoding="utf-8")
    assert "found=1" in text
    assert chosen.filename not in text
    assert isinstance(store.get(exact.url), Missing)
    assert isinstance(store.get(chosen.url), Stored)
    stamp = await scratch_conn.fetchval("SELECT report_at FROM nba_injury_report_rows")
    assert stamp == chosen.instant.astimezone(UTC)
    assert stamp != exact.instant.astimezone(UTC)


@pytest.mark.asyncio
async def test_spring_forward_backfill_uses_the_file_from_before_the_gap(
    scratch_conn: asyncpg.Connection, tmp_path: Path
) -> None:
    """The only posted PDF is 1:45 AM. Noon is the decision time. That file is already posted.

    Marking the day done without it records a miss for a report that existed before T.
    """
    moment = datetime(2026, 3, 8, 12, 0, tzinfo=ET)
    tip = _tip(moment.astimezone(UTC) + timedelta(hours=3))
    game_date = date(2026, 3, 8)
    await _prepare(scratch_conn, [(31, 2025, game_date, tip, False)])
    early = report_slot(datetime(2026, 3, 8, 1, 45, tzinfo=ET))
    after = report_slot(moment.astimezone(UTC) + timedelta(hours=2))
    clock = FakeClock()
    client, transport = _client(
        _by_name(
            {
                early.filename: _pdf(_title(early.instant)),
                after.filename: _pdf(_title(after.instant)),
            }
        ),
        clock,
    )
    store = _store(tmp_path)
    report = await run_injury_season(
        scratch_conn,
        season=2025,
        store=store,
        clock=clock,
        client=client,
        dry_run=False,
        no_fetch=False,
        restart=False,
    )
    used_early = early.url in transport.urls
    assert report.found == 1, (
        f"found={report.found} missing={report.missing} paused={report.paused} "
        f"done={_done_file(store, 2025, game_date).is_file()} used_early={used_early} "
        f"after_fetched={after.url in transport.urls}"
    )
    assert used_early is True
    assert after.url not in transport.urls
    stamp = await scratch_conn.fetchval("SELECT report_at FROM nba_injury_report_rows")
    assert stamp == early.instant.astimezone(UTC)
    assert _done_file(store, 2025, game_date).is_file()


def test_qa_module_does_not_build_cdn_payloads_inline() -> None:
    """Status, headers, and bodies for the CDN come from the fixture directory."""
    source = Path(__file__).read_text(encoding="utf-8")
    for needle in (
        "headers" + "={",
        "content=" + "b" + '"',
        "content=" + "b" + "'",
        '{"' + "Content-Type" + '"',
        "status" + "_code=" + "4",
        "status" + "_code=" + "5",
    ):
        assert needle not in source, needle
