"""SPO-163: wire the player catalog into injury ingest and name the miss.

The alias cases use the nickname strings stored in ``_ALIASES``.
Every inserted row uses a made-up name. Nothing here reads a PDF from
disk or calls the network.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.migrations.runner import upgrade
from app.services.injury_report_fetcher import FakeClock
from app.services.injury_report_ingest import ingest_fetch_results
from app.services.injury_report_names import match_report_name
from app.services.injury_report_slots import slots_for_tips
from app.services.injury_report_store import LocalInjuryReportStore
from app.services.injury_report_types import RunReport, Stored
from tests.test_spo151_player_ids import BOS, SEASON, _catalog, _player
from tests.test_spo157_qa_review import _b_line, _layout_b, _put

PLAYER_ID = 88001
PLAYER = "Zzebrafi, Quinn"
TIP_2024 = datetime(2024, 11, 15, 0, 0, tzinfo=UTC)
TIP_2025 = datetime(2025, 12, 24, 0, 0, tzinfo=UTC)


def test_new_aliases_resolve_on_that_team_and_season() -> None:
    """Each new nickname maps to one catalog spelling. A decoy does not take the id."""
    catalog = _catalog(
        _player(1, "Nah'Shon", "Hyland", (BOS, SEASON)),
        _player(2, "Carlton", "Carrington", (BOS, SEASON)),
        _player(3, "David", "Jones", (BOS, SEASON)),
        _player(4, "Nigel", "Hayes", (BOS, SEASON)),
        _player(5, "Kenyon", "Martin Jr.", (BOS, SEASON)),
        _player(6, "Cameron", "Reddish", (BOS, SEASON)),
        _player(11, "Noah", "Hyland", (BOS, SEASON)),
        _player(12, "Cade", "Carrington", (BOS, SEASON)),
        _player(13, "Cade", "Reddish", (BOS, SEASON)),
    )
    cases = (
        ("Hyland, Bones", 1),
        ("Carrington, Bub", 2),
        ("Jones Garcia, David", 3),
        ("Hayes-Davis, Nigel", 4),
        ("Martin, KJ", 5),
        ("Reddish, Cam", 6),
    )
    for raw, player_id in cases:
        decision = match_report_name(
            raw, team_id=BOS, season=SEASON, catalog=catalog, g_league=False
        )
        assert decision.bdl_player_id == player_id, raw
        assert decision.match_method == "exact_team_season", raw
        assert decision.on_review_list is False


def test_shared_alias_target_stays_without_an_id() -> None:
    """Two catalog players who fold to the alias target are not one person."""
    catalog = _catalog(
        _player(5, "Kenyon", "Martin Jr.", (BOS, SEASON)),
        _player(50, "Kenyon", "Martin", (BOS, SEASON)),
    )
    decision = match_report_name(
        "Martin, KJ",
        team_id=BOS,
        season=SEASON,
        catalog=catalog,
        g_league=False,
    )
    assert decision.bdl_player_id is None
    assert decision.match_method == "ambiguous"


def test_no_candidate_is_unmatched_and_two_candidates_are_ambiguous() -> None:
    """A miss and a tie do not share a method. G League keeps the same split."""
    catalog = _catalog(_player(1, "Quinn", "Zzebrafi", (BOS, SEASON)))
    missing = match_report_name(
        "Nobody, Special",
        team_id=BOS,
        season=SEASON,
        catalog=catalog,
        g_league=False,
    )
    assert missing.bdl_player_id is None
    assert missing.match_method == "unmatched"
    assert missing.on_review_list is True
    missing_g = match_report_name(
        "Nobody, Special",
        team_id=BOS,
        season=SEASON,
        catalog=catalog,
        g_league=True,
    )
    assert missing_g.match_method == "unmatched_g_league"
    assert missing_g.on_review_list is False

    shared = _catalog(
        _player(1, "Quinn", "Zzebrafi", (BOS, SEASON)),
        _player(2, "Quinn", "Zzebrafi", (BOS, SEASON)),
    )
    ambiguous = match_report_name(
        "Zzebrafi, Quinn",
        team_id=BOS,
        season=SEASON,
        catalog=shared,
        g_league=False,
    )
    assert ambiguous.bdl_player_id is None
    assert ambiguous.match_method == "ambiguous"
    assert ambiguous.on_review_list is True
    ambiguous_g = match_report_name(
        "Zzebrafi, Quinn",
        team_id=BOS,
        season=SEASON,
        catalog=shared,
        g_league=True,
    )
    assert ambiguous_g.bdl_player_id is None
    assert ambiguous_g.match_method == "ambiguous_g_league"
    assert ambiguous_g.on_review_list is False


@pytest_asyncio.fixture
async def db(scratch_conn: asyncpg.Connection) -> asyncpg.Connection:
    applied = await upgrade(scratch_conn)
    assert applied[-1] == "007"
    await scratch_conn.execute(
        """
        INSERT INTO seasons (league, season_start_year, label) VALUES
            ('nba', 2023, '2023-24'),
            ('nba', 2024, '2024-25'),
            ('nba', 2025, '2025-26');
        INSERT INTO teams (league, bdl_team_id, abbreviation, full_name) VALUES
            ('nba', 2, 'BOS', 'Boston Celtics'),
            ('nba', 20, 'NYK', 'New York Knicks');
        INSERT INTO games (
            league, bdl_game_id, season, date, datetime_utc, status_state,
            season_type, home_team_id, visitor_team_id
        ) VALUES
            ('nba', 701, 2023, '2024-01-15', '2024-01-16 02:00:00+00',
             'scheduled', 'regular_season', 20, 2),
            ('nba', 801, 2024, '2024-11-14', '2024-11-15 00:00:00+00',
             'scheduled', 'regular_season', 20, 2),
            ('nba', 802, 2025, '2025-12-23', '2025-12-24 00:00:00+00',
             'scheduled', 'regular_season', 20, 2);
        INSERT INTO players (
            league, bdl_player_id, first_name, last_name, display_name
        ) VALUES
            ('nba', 88001, 'Quinn', 'Zzebrafi', 'Quinn Zzebrafi'),
            ('nba', 4242, 'Alex', 'Doe', 'Alex Doe');
        INSERT INTO player_game_stats (
            league, bdl_stat_id, bdl_game_id, bdl_player_id, bdl_team_id,
            season, date, dnp
        ) VALUES
            ('nba', 9001, 801, 88001, 2, 2024, '2024-11-14', true),
            ('nba', 9002, 701, 88001, 2, 2023, '2024-01-15', true);
        """
    )
    return scratch_conn


def _report(game_date: str, *, title: str, extra: str | None = None) -> bytes:
    lines = [
        _b_line(
            game_date=game_date,
            player=PLAYER,
            status="Out",
            reason="Rest",
        )
    ]
    if extra is not None:
        lines.append(
            _b_line(
                game_date=game_date,
                player=extra,
                team="New York Knicks",
                status="Out",
                reason="Rest",
            )
        )
    return _layout_b(title, lines)


async def _rows(conn: asyncpg.Connection) -> list[dict]:
    found = await conn.fetch(
        """
        SELECT id, league, report_at, game_date, game_time_et, matchup,
               team_name, bdl_game_id, bdl_team_id, player_raw, bdl_player_id,
               match_method, status, reason, category, previous_status,
               not_yet_submitted, all_players_available
        FROM nba_injury_report_rows
        ORDER BY id
        """
    )
    return [dict(row) for row in found]


def _changed(before: dict, after: dict) -> set[str]:
    return {key for key in before if before[key] != after[key]}


@pytest.mark.asyncio
async def test_backfill_passes_one_catalog_and_rows_get_ids(
    db: asyncpg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two seasons, two PDFs, one catalog load. The made-up name gets an id."""
    from app.backfill.injury_reports import run_injury_backfill
    import app.backfill.injury_reports as backfill

    calls = {"n": 0}
    real = getattr(backfill, "catalog_from_database", None)

    async def _wrapped(conn: asyncpg.Connection, league: str):
        calls["n"] += 1
        if real is None:
            from app.services.injury_report_match import catalog_from_database
            return await catalog_from_database(conn, league)
        return await real(conn, league)

    monkeypatch.setattr(backfill, "catalog_from_database", _wrapped, raising=False)
    store = LocalInjuryReportStore(tmp_path / "pdfs")
    first = slots_for_tips([TIP_2024])[0]
    second = slots_for_tips([TIP_2025])[0]
    _put(
        store,
        first.filename,
        _report(
            "11/14/2024",
            title="Injury Report: 11/14/24 03:30 PM",
            extra="Nobody, Special",
        ),
        datetime(2024, 11, 14, 20, 30, tzinfo=UTC),
    )
    _put(
        store,
        second.filename,
        _report("12/23/2025", title="Injury Report: 12/23/25 03:30 PM"),
        datetime(2025, 12, 23, 20, 30, tzinfo=UTC),
    )
    await run_injury_backfill(
        db,
        seasons=[2024, 2025],
        store=store,
        clock=FakeClock(),
        client=None,
        dry_run=False,
        no_fetch=True,
        restart=frozenset(),
    )
    assert calls["n"] == 1
    rows = await _rows(db)
    named = [row for row in rows if row["player_raw"] == PLAYER]
    assert len(named) == 2
    assert {row["bdl_player_id"] for row in named} == {PLAYER_ID}
    assert {row["match_method"] for row in named} == {
        "exact_team_season",
        "exact_other_season",
    }
    missed = next(row for row in rows if row["player_raw"] == "Nobody, Special")
    assert missed["bdl_player_id"] is None
    assert missed["match_method"] == "unmatched"


@pytest.mark.asyncio
async def test_scheduler_ingest_passes_one_catalog(
    db: asyncpg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fetch job's ingest loads the catalog once and fills the new row."""
    import app.services.injury_report_ingest as ingest

    calls = {"n": 0}
    real = getattr(ingest, "catalog_from_database", None)

    async def _wrapped(conn: asyncpg.Connection, league: str):
        calls["n"] += 1
        if real is None:
            from app.services.injury_report_match import catalog_from_database
            return await catalog_from_database(conn, league)
        return await real(conn, league)

    monkeypatch.setattr(ingest, "catalog_from_database", _wrapped, raising=False)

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
    store = LocalInjuryReportStore(tmp_path)
    moment = datetime(2024, 1, 15, 22, 30, tzinfo=UTC)
    base = "https://ak-static.cms.nba.com/referee/injury/"
    _put(
        store,
        "Injury-Report_2024-01-15_05PM.pdf",
        _report("01/15/2024", title="Injury Report: 01/15/24 05:30 PM"),
        moment,
    )
    _put(
        store,
        "Injury-Report_2024-01-15_06PM.pdf",
        _report("01/15/2024", title="Injury Report: 01/15/24 06:30 PM"),
        moment,
    )
    stored = []
    for name in (
        "Injury-Report_2024-01-15_05PM.pdf",
        "Injury-Report_2024-01-15_06PM.pdf",
    ):
        item = store.get(base + name)
        assert isinstance(item, Stored)
        stored.append(item)
    await ingest_fetch_results(RunReport(tuple(stored), paused=False, requests_made=0))
    assert calls["n"] == 1
    rows = await _rows(db)
    assert len(rows) == 2
    assert {row["bdl_player_id"] for row in rows} == {PLAYER_ID}
    assert {row["match_method"] for row in rows} == {"exact_team_season"}


@pytest.mark.asyncio
async def test_ingest_script_passes_one_catalog(
    db: asyncpg.Connection,
    scratch_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cache script builds the catalog once. The row stores the id."""
    import backend.scripts.ingest_injury_reports as script
    from app.settings import settings

    calls = {"n": 0}
    real = getattr(script, "catalog_from_database", None)

    async def _wrapped(conn: asyncpg.Connection, league: str):
        calls["n"] += 1
        if real is None:
            from app.services.injury_report_match import catalog_from_database
            return await catalog_from_database(conn, league)
        return await real(conn, league)

    monkeypatch.setattr(script, "catalog_from_database", _wrapped, raising=False)
    monkeypatch.setattr(settings, "database_url", scratch_dsn)
    monkeypatch.setattr(settings, "injury_pdf_dir", str(tmp_path))
    store = LocalInjuryReportStore(tmp_path)
    _put(
        store,
        "Injury-Report_2024-01-15_05PM.pdf",
        _report("01/15/2024", title="Injury Report: 01/15/24 05:30 PM"),
        datetime(2024, 1, 15, 22, 30, tzinfo=UTC),
    )
    code = await script._run(dry_run=False)
    assert code == 0
    assert calls["n"] == 1
    rows = await _rows(db)
    assert rows[0]["bdl_player_id"] == PLAYER_ID
    assert rows[0]["match_method"] == "exact_team_season"


async def _seed_open_rows(conn: asyncpg.Connection) -> None:
    moment = datetime(2024, 1, 15, 22, 30, tzinfo=UTC)
    await conn.execute(
        """
        INSERT INTO nba_injury_report_rows (
            league, report_at, game_date, game_time_et, matchup, team_name,
            bdl_game_id, bdl_team_id, player_raw, status, reason,
            previous_status, not_yet_submitted, all_players_available
        ) VALUES
            ('nba', $1, '2024-01-15', '07:00 (ET)', 'BOS@NYK', 'Boston Celtics',
             701, 2, 'Zzebrafi, Quinn', 'Out', 'Rest', 'Questionable', false, false),
            ('nba', $1, '2024-01-15', '07:00 (ET)', 'BOS@NYK', 'New York Knicks',
             701, 20, 'Nobody, Special', 'Out', 'Rest', NULL, false, false)
        """,
        moment,
    )
    await conn.execute(
        """
        INSERT INTO nba_injury_report_rows (
            league, report_at, game_date, game_time_et, matchup, team_name,
            bdl_game_id, bdl_team_id, player_raw, bdl_player_id, match_method,
            status, reason, not_yet_submitted, all_players_available
        ) VALUES (
            'nba', $1, '2024-01-15', '07:00 (ET)', 'BOS@NYK', 'Boston Celtics',
            701, 2, 'Doe, Alex', 4242, 'held', 'Out', 'Rest', false, false
        )
        """,
        moment,
    )


@pytest.mark.asyncio
async def test_rematch_dry_run_writes_nothing(
    db: asyncpg.Connection,
    scratch_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Dry-run returns the methods it would store and leaves every column."""
    from app.settings import settings
    from app.services.injury_report_match import (
        catalog_from_database,
        format_rematch_counts,
        rematch_injury_rows,
    )
    import backend.scripts.rematch_injury_reports as rematch_script

    await _seed_open_rows(db)
    before = await _rows(db)
    catalog = await catalog_from_database(db, "nba")
    report = await rematch_injury_rows(db, league="nba", catalog=catalog, dry_run=True)
    assert report.updated == 0
    assert await _rows(db) == before
    text = format_rematch_counts(report.counts)
    assert "exact_team_season=1" in text
    assert "unmatched=1" in text
    assert "held=1" in text
    assert "Zzebrafi" not in text
    assert "Nobody" not in text
    monkeypatch.setattr(settings, "database_url", scratch_dsn)
    code = await rematch_script._run(dry_run=True)
    printed = capsys.readouterr().out
    assert code == 0
    assert "dry_run=true" in printed
    assert "exact_team_season=1" in printed
    assert "Zzebrafi" not in printed
    assert "Nobody" not in printed
    assert await _rows(db) == before


@pytest.mark.asyncio
async def test_rematch_is_idempotent_and_touches_two_columns(
    db: asyncpg.Connection,
) -> None:
    """The first run fills two columns. The second run updates zero rows."""
    from app.services.injury_report_match import (
        catalog_from_database,
        rematch_injury_rows,
    )

    await _seed_open_rows(db)
    before = await _rows(db)
    catalog = await catalog_from_database(db, "nba")
    first = await rematch_injury_rows(db, league="nba", catalog=catalog, dry_run=False)
    assert first.updated == 2
    after = await _rows(db)
    by_name = {row["player_raw"]: row for row in after}
    quinn = by_name[PLAYER]
    assert quinn["bdl_player_id"] == PLAYER_ID
    assert quinn["match_method"] == "exact_team_season"
    assert _changed(before[0], quinn) == {"bdl_player_id", "match_method"}
    nobody = by_name["Nobody, Special"]
    assert nobody["bdl_player_id"] is None
    assert nobody["match_method"] == "unmatched"
    assert _changed(
        next(row for row in before if row["player_raw"] == "Nobody, Special"),
        nobody,
    ) == {"match_method"}
    held = by_name["Doe, Alex"]
    assert held["bdl_player_id"] == 4242
    assert held["match_method"] == "held"
    assert _changed(
        next(row for row in before if row["player_raw"] == "Doe, Alex"),
        held,
    ) == set()
    second = await rematch_injury_rows(db, league="nba", catalog=catalog, dry_run=False)
    assert second.updated == 0
    assert await _rows(db) == after
    assert second.counts == first.counts


@pytest.mark.asyncio
async def test_a_near_name_does_not_replace_a_stored_exact_id(
    db: asyncpg.Connection,
) -> None:
    """A stored exact id stays when the catalog only has a near name.

    The near name would be ``fuzzy_team`` for a different id. That write
    is refused and counted as ``kept``. An unresolved method may take
    the different id. A second pass updates nothing.
    """
    from app.services.injury_report_match import _may_replace, rematch_injury_rows

    assert _may_replace(88001, "exact_team_season", 77021, "fuzzy_team") is False
    assert _may_replace(88001, "unmatched", 77021, "fuzzy_team") is True
    await db.execute(
        """
        INSERT INTO nba_injury_report_rows (
            league, report_at, game_date, game_time_et, matchup, team_name,
            bdl_game_id, bdl_team_id, player_raw, bdl_player_id, match_method,
            status, reason, not_yet_submitted, all_players_available
        ) VALUES (
            'nba', $1, '2024-01-15', '07:00 (ET)', 'BOS@NYK', 'Boston Celtics',
            701, 2, 'Zzebrafi, Quinn', 88001, 'exact_team_season',
            'Out', 'Rest', false, false
        )
        """,
        datetime(2024, 1, 15, 22, 30, tzinfo=UTC),
    )
    near = _catalog(_player(77021, "Quin", "Zzebrafi", (2, 2023)))
    before = await _rows(db)
    report = await rematch_injury_rows(db, league="nba", catalog=near, dry_run=False)
    assert report.updated == 0
    assert report.kept[0].rows == 1
    assert await _rows(db) == before
    assert before[0]["bdl_player_id"] == 88001
    assert before[0]["match_method"] == "exact_team_season"
    second = await rematch_injury_rows(db, league="nba", catalog=near, dry_run=False)
    assert second.updated == 0
    assert await _rows(db) == before


@pytest.mark.asyncio
async def test_an_exact_match_replaces_a_cross_season_id(
    db: asyncpg.Connection,
) -> None:
    """A wrong cross-season id is replaced only by an exact decision.

    ``exact_team_season`` and ``exact_season`` may change the id.
    ``fuzzy_team`` and ``surname_initial`` may not. A second pass
    updates nothing.
    """
    from app.services.injury_report_match import _may_replace, rematch_injury_rows

    assert _may_replace(88001, "exact_other_season", 77011, "exact_team_season") is True
    assert _may_replace(88001, "exact_other_season", 77012, "exact_season") is True
    assert _may_replace(88001, "exact_other_season", 77021, "fuzzy_team") is False
    assert _may_replace(88001, "exact_other_season", 77031, "surname_initial") is False
    await db.execute(
        """
        INSERT INTO nba_injury_report_rows (
            league, report_at, game_date, game_time_et, matchup, team_name,
            bdl_game_id, bdl_team_id, player_raw, bdl_player_id, match_method,
            status, reason, not_yet_submitted, all_players_available
        ) VALUES (
            'nba', $1, '2024-01-15', '07:00 (ET)', 'BOS@NYK', 'Boston Celtics',
            701, 2, 'Zzebrafi, Quinn', 88001, 'exact_other_season',
            'Out', 'Rest', false, false
        )
        """,
        datetime(2024, 1, 15, 22, 30, tzinfo=UTC),
    )
    catalog = _catalog(_player(77011, "Quinn", "Zzebrafi", (2, 2023)))
    report = await rematch_injury_rows(db, league="nba", catalog=catalog, dry_run=False)
    assert report.updated == 1
    assert report.kept == ()
    row = (await _rows(db))[0]
    assert row["bdl_player_id"] == 77011
    assert row["match_method"] == "exact_team_season"
    second = await rematch_injury_rows(db, league="nba", catalog=catalog, dry_run=False)
    assert second.updated == 0


def test_g_league_is_a_whole_word() -> None:
    """``BIG-League`` and ``BIG League`` are not G League."""
    from app.services.injury_report_names import is_g_league

    assert is_g_league("BIG-League", None) is False
    assert is_g_league("BIG League", None) is False
    assert is_g_league("GLeague", None) is False
    assert is_g_league("G League", None) is True
    assert is_g_league(None, "G-League") is True


def test_kept_count_is_printed_on_the_season_line() -> None:
    """A refused downgrade is ``kept=N`` after the method counts."""
    from app.services.injury_report_match import RematchCount, format_rematch_counts

    text = format_rematch_counts(
        (RematchCount(2023, "exact_team_season", 1),),
        (RematchCount(2023, "kept", 1),),
    )
    assert text == "2023-24 exact_team_season=1 kept=1"


def test_hyphenated_g_league_matches_the_feature_reader() -> None:
    """``G-League`` is G League for the matcher and for the feature count."""
    from app.ml.absence import _is_g_league
    from app.ml.load import OfficialReportRow
    from app.services.injury_report_names import is_g_league

    assert is_g_league("G-League", None) is True
    assert is_g_league(None, "G League - Two-Way") is True
    row = OfficialReportRow(
        "nba",
        datetime(2024, 1, 15, tzinfo=UTC),
        1,
        BOS,
        "Two, Way",
        None,
        "Out",
        "G-League",
        None,
        False,
        False,
    )
    assert _is_g_league(row) is True


@pytest.mark.asyncio
async def test_backfill_stores_pdfs_when_the_catalog_query_fails(
    db: asyncpg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A catalog error does not drop the cached PDFs. The method stays null."""
    import logging

    import app.backfill.injury_reports as backfill
    from app.backfill.injury_reports import run_injury_backfill

    async def _boom(_conn: asyncpg.Connection, _league: str) -> object:
        raise asyncpg.PostgresError("catalog select failed")

    monkeypatch.setattr(backfill, "catalog_from_database", _boom)
    store = LocalInjuryReportStore(tmp_path / "pdfs")
    slot = slots_for_tips([TIP_2024])[0]
    _put(
        store,
        slot.filename,
        _report("11/14/2024", title="Injury Report: 11/14/24 03:30 PM"),
        datetime(2024, 11, 14, 20, 30, tzinfo=UTC),
    )
    with caplog.at_level(logging.WARNING, logger="app.backfill.injury_reports"):
        await run_injury_backfill(
            db,
            seasons=[2024],
            store=store,
            clock=FakeClock(),
            client=None,
            dry_run=False,
            no_fetch=True,
            restart=frozenset(),
        )
    rows = await _rows(db)
    assert rows
    assert rows[0]["player_raw"] == PLAYER
    assert rows[0]["bdl_player_id"] is None
    assert rows[0]["match_method"] is None
    blob = " ".join(caplog.messages)
    assert "PostgresError" in blob
    assert "catalog select failed" not in blob
    assert "Zzebrafi" not in blob


@pytest.mark.asyncio
async def test_match_method_has_no_check_constraint(db: asyncpg.Connection) -> None:
    """ambiguous is plain text. No migration is required to store it."""
    found = await db.fetch(
        """
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'nba_injury_report_rows'::regclass
          AND pg_get_constraintdef(oid) ILIKE '%match_method%'
        """
    )
    assert list(found) == []
