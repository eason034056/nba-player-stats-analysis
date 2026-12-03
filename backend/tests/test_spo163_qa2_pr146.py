"""Recheck for PR 146 at 0037253. Synthetic ids only.

These tests do not call the network and do not embed an external API body.
PDFs are built by the local layout helper already used by the injury tests.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

from app.migrations.runner import upgrade
from app.ml.absence import _is_g_league, _unmatched_listed
from app.ml.load import OfficialReportRow
from app.services.injury_report_names import is_g_league
from tests.test_spo151_player_ids import _catalog, _player
from tests.test_spo157_qa_review import _put
from tests.test_spo163_injury_name_matching import TIP_2024, TIP_2025, _report
from tests.test_spo163_qa_pr146 import _MINUTE, _injury_rows, _players, _seed_named

_DSN_TEXT = "postgresql://qa:secret-dsn-pr146@127.0.0.1:5441/scratch"
_SECRET = "secret-dsn-pr146"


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
            ('nba', 88001, 'Quinn', 'Zzebrafi', 'Quinn Zzebrafi');
        INSERT INTO player_game_stats (
            league, bdl_stat_id, bdl_game_id, bdl_player_id, bdl_team_id,
            season, date, dnp
        ) VALUES
            ('nba', 9001, 801, 88001, 2, 2024, '2024-11-14', true),
            ('nba', 9002, 701, 88001, 2, 2023, '2024-01-15', true);
        """
    )
    return scratch_conn


def _line(reason: str | None, category: str | None = None, player_id: int | None = None) -> OfficialReportRow:
    return OfficialReportRow(
        "nba",
        _MINUTE,
        1,
        2,
        "Zzebrafi, Quinn",
        player_id,
        "Out",
        reason,
        category,
        False,
        False,
    )


def test_may_replace_allows_a_different_id_only_when_reopenable() -> None:
    """A null stored id is filled. The same id may change method.

    A different non-null id is written only when the stored method is
    in ``_REOPENABLE``. Clearing a stored id is refused. ``held`` is
    skipped earlier, by the rematch loop.
    """
    from app.services.injury_report_match import _REOPENABLE, _may_replace

    methods = (
        None,
        "unmatched",
        "ambiguous",
        "unmatched_g_league",
        "ambiguous_g_league",
        "exact_other_season",
        "exact_team_season",
        "fuzzy_team",
        "held",
    )
    for method in methods:
        assert _may_replace(None, method, 5, "exact_team_season") is True
        assert _may_replace(None, method, None, "exact_team_season") is True
        assert _may_replace(5, method, 5, "exact_team_season") is True
        assert _may_replace(5, method, None, "exact_team_season") is False
        assert _may_replace(5, method, 9, "exact_team_season") is (method in _REOPENABLE)
    assert _may_replace(5, "exact_team_season", 9, "exact_team_season") is False
    assert _may_replace(5, "fuzzy_team", 9, "fuzzy_team") is False
    assert _may_replace(5, "exact_other_season", 9, "exact_team_season") is True


@pytest.mark.asyncio
async def test_rematch_keeps_improvements_and_refuses_a_clear(
    db: asyncpg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each legitimate write lands. A null answer does not clear a stored id.

    A different player id is kept when the stored method is closed.
    ``exact_other_season`` is reopenable, so 88001 becomes 77011.
    ``exact_team_season`` stays. ``kept`` counts refused clears and
    refused replacements. The printed line and the log have counts only.
    """
    from app.services.injury_report_match import (
        format_rematch_counts,
        rematch_injury_rows,
    )

    await _seed_named(
        db, league="nba", player_raw="Zzebrafi, Quinn", player_id=None, method="unmatched"
    )
    await _seed_named(
        db,
        league="nba",
        player_raw="Zzebrafi, Quinn",
        player_id=None,
        method="ambiguous",
        team_id=20,
        team_name="Synthetic New York",
    )
    catalog = _catalog(_player(88001, "Quinn", "Zzebrafi", (2, 2023), (20, 2023)))
    filled = await rematch_injury_rows(db, league="nba", catalog=catalog, dry_run=False)
    assert filled.updated == 2
    assert filled.kept == ()
    stored = await _injury_rows(db)
    assert {row["bdl_player_id"] for row in stored} == {88001}
    assert {row["match_method"] for row in stored} == {"exact_team_season"}
    again = await rematch_injury_rows(db, league="nba", catalog=catalog, dry_run=False)
    assert again.updated == 0
    assert await _injury_rows(db) == stored

    await db.execute("DELETE FROM nba_injury_report_rows")
    await _seed_named(
        db,
        league="nba",
        player_raw="Zzebrafi, Quinn",
        player_id=88001,
        method="exact_other_season",
    )
    same_team = _catalog(_player(88001, "Quinn", "Zzebrafi", (2, 2023)))
    same = await rematch_injury_rows(db, league="nba", catalog=same_team, dry_run=False)
    assert same.updated == 1
    assert same.kept == ()
    row = (await _injury_rows(db))[0]
    assert row["bdl_player_id"] == 88001
    assert row["match_method"] == "exact_team_season"

    before = await _injury_rows(db)
    players_before = await _players(db)
    with caplog.at_level(logging.INFO, logger="app.services.injury_report_match"):
        dry = await rematch_injury_rows(db, league="nba", catalog=_catalog(), dry_run=True)
    assert dry.updated == 0
    assert dry.kept[0].rows == 1
    text = format_rematch_counts(dry.counts, dry.kept)
    assert text == "2023-24 exact_team_season=1 kept=1"
    blob = text + " " + " ".join(caplog.messages)
    assert "Zzebrafi" not in blob
    assert "88001" not in blob
    assert await _injury_rows(db) == before
    assert await _players(db) == players_before
    kept = await rematch_injury_rows(db, league="nba", catalog=_catalog(), dry_run=False)
    assert kept.updated == 0
    assert kept.kept[0].rows == 1
    assert await _injury_rows(db) == before
    second = await rematch_injury_rows(db, league="nba", catalog=_catalog(), dry_run=False)
    assert second.updated == 0
    assert second.kept[0].rows == 1

    await db.execute(
        "UPDATE nba_injury_report_rows SET match_method = 'exact_other_season'"
    )
    other = _catalog(_player(77011, "Quinn", "Zzebrafi", (2, 2023)))
    swapped = await rematch_injury_rows(db, league="nba", catalog=other, dry_run=False)
    assert swapped.updated == 1
    assert swapped.kept == ()
    row = (await _injury_rows(db))[0]
    assert row["bdl_player_id"] == 77011
    assert row["match_method"] == "exact_team_season"
    again_other = await rematch_injury_rows(db, league="nba", catalog=other, dry_run=False)
    assert again_other.updated == 0

    await db.execute(
        """
        UPDATE nba_injury_report_rows
        SET bdl_player_id = 88001, match_method = 'exact_team_season'
        """
    )
    fuzzy = _catalog(_player(77021, "Quin", "Zzebrafi", (2, 2023)))
    weaker = await rematch_injury_rows(db, league="nba", catalog=fuzzy, dry_run=False)
    assert weaker.updated == 0
    assert weaker.kept[0].rows == 1
    row = (await _injury_rows(db))[0]
    assert row["bdl_player_id"] == 88001
    assert row["match_method"] == "exact_team_season"
    assert "Quin" not in " ".join(caplog.messages)


@pytest.mark.asyncio
async def test_held_is_not_a_kept_clear(db: asyncpg.Connection) -> None:
    """``held`` is skipped before the null guard, so it is not ``kept``."""
    from app.services.injury_report_match import rematch_injury_rows

    await _seed_named(
        db,
        league="nba",
        player_raw="Doe, Alex",
        player_id=88001,
        method="held",
    )
    before = await _injury_rows(db)
    report = await rematch_injury_rows(
        db,
        league="nba",
        catalog=_catalog(_player(77011, "Alex", "Doe", (2, 2023))),
        dry_run=False,
    )
    assert report.updated == 0
    assert report.kept == ()
    assert report.counts[0].match_method == "held"
    assert await _injury_rows(db) == before


def _patch_catalog(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> dict[str, int]:
    import app.backfill.injury_reports as backfill

    calls = {"n": 0}

    async def _boom(_conn: asyncpg.Connection, _league: str) -> object:
        calls["n"] += 1
        raise error

    monkeypatch.setattr(backfill, "catalog_from_database", _boom)
    return calls


async def _two_cached_seasons(db: asyncpg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException) -> dict[str, int]:
    from app.backfill.injury_reports import run_injury_backfill
    from app.services.injury_report_fetcher import FakeClock
    from app.services.injury_report_slots import slots_for_tips
    from app.services.injury_report_store import LocalInjuryReportStore

    calls = _patch_catalog(monkeypatch, error)
    store = LocalInjuryReportStore(tmp_path / "pdfs")
    first = slots_for_tips([TIP_2024])[0]
    second = slots_for_tips([TIP_2025])[0]
    _put(
        store,
        first.filename,
        _report("11/14/2024", title="Injury Report: 11/14/24 03:30 PM"),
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
    return calls


@pytest.mark.asyncio
async def test_catalog_postgres_error_loads_once_and_logs_the_type_only(
    db: asyncpg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed load is not tried again for the second season.

    The warning is the exception class. The message, the DSN, and the
    player name are not in the log.
    """
    message = f"{_DSN_TEXT} catalog select failed Zzebrafi"
    with caplog.at_level(logging.WARNING, logger="app.backfill.injury_reports"):
        calls = await _two_cached_seasons(
            db,
            tmp_path,
            monkeypatch,
            asyncpg.PostgresError(message),
        )
    assert calls["n"] == 1
    rows = await _injury_rows(db)
    assert len(rows) == 2
    assert {row["match_method"] for row in rows} == {None}
    assert {row["bdl_player_id"] for row in rows} == {None}
    blob = " ".join(caplog.messages)
    assert "PostgresError" in blob
    assert "catalog select failed" not in blob
    assert _SECRET not in blob
    assert "Zzebrafi" not in blob
    assert "5441" not in blob


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OSError("catalog os"), ConnectionError("catalog conn")])
async def test_a_non_postgres_catalog_error_aborts_the_backfill(
    db: asyncpg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    """OSError and ConnectionError are not treated as an empty catalog."""
    with pytest.raises(type(error), match=str(error)):
        await _two_cached_seasons(db, tmp_path, monkeypatch, error)
    assert await _injury_rows(db) == []


@pytest.mark.asyncio
async def test_ingest_catalog_error_logs_the_type_and_other_errors_abort(
    db: asyncpg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The scheduler ingest has the same split as the backfill."""
    from app.services.db import db_service
    from app.services.injury_report_ingest import ingest_fetch_results
    from app.services.injury_report_store import LocalInjuryReportStore
    from app.services.injury_report_types import RunReport, Stored
    from tests.test_spo157_qa_review import _b_line, _layout_b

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

    monkeypatch.setattr(db_service, "_pool", _Pool(db))
    store = LocalInjuryReportStore(tmp_path)
    _put(
        store,
        "Injury-Report_2024-01-15_05PM.pdf",
        _layout_b(
            "Injury Report: 01/15/24 05:30 PM",
            [_b_line(game_date="01/15/2024", player="Zzebrafi, Quinn", status="Out", reason="Rest")],
        ),
        _MINUTE,
    )
    item = store.get("https://ak-static.cms.nba.com/referee/injury/Injury-Report_2024-01-15_05PM.pdf")
    assert isinstance(item, Stored)
    report = RunReport((item,), paused=False, requests_made=0)

    async def _postgres(_conn: asyncpg.Connection, _league: str) -> object:
        raise asyncpg.PostgresError(f"{_DSN_TEXT} catalog select failed Zzebrafi")

    monkeypatch.setattr("app.services.injury_report_ingest.catalog_from_database", _postgres)
    with caplog.at_level(logging.WARNING, logger="app.services.injury_report_ingest"):
        await ingest_fetch_results(report)
    blob = " ".join(caplog.messages)
    assert "PostgresError" in blob
    assert "catalog select failed" not in blob
    assert _SECRET not in blob
    assert "Zzebrafi" not in blob
    rows = await _injury_rows(db)
    assert len(rows) == 1
    assert rows[0]["match_method"] is None

    async def _os(_conn: asyncpg.Connection, _league: str) -> object:
        raise OSError("catalog os")

    monkeypatch.setattr("app.services.injury_report_ingest.catalog_from_database", _os)
    with pytest.raises(OSError, match="catalog os"):
        await ingest_fetch_results(report)


def test_g_league_spellings_and_the_feature_count() -> None:
    """Space, hyphen, and lower case match as whole words. Nearby words do not.

    ``BIG League`` and ``BIG-League`` are not G League.
    ``League`` and ``GLeague`` are not. A matched id is still not a miss.
    """
    assert is_g_league("G League", None) is True
    assert is_g_league(None, "G League") is True
    assert is_g_league("G-League", None) is True
    assert is_g_league(None, "g-league") is True
    assert is_g_league("G League - Two-Way", "Injury") is True
    assert is_g_league("League", None) is False
    assert is_g_league("GLeague", None) is False
    assert is_g_league("Rest", "Injury") is False
    assert is_g_league(None, None) is False
    assert is_g_league("BIG League", None) is False
    assert is_g_league("BIG-League", None) is False

    assert _unmatched_listed((_line("Rest"),)) == 1
    assert _unmatched_listed((_line("G League"),)) == 0
    assert _unmatched_listed((_line("G-League"),)) == 0
    assert _unmatched_listed((_line("g-league"),)) == 0
    assert _unmatched_listed((_line(None, "G League"),)) == 0
    assert _unmatched_listed((_line("League"),)) == 1
    assert _unmatched_listed((_line("GLeague"),)) == 1
    assert _unmatched_listed((_line("BIG League"),)) == 1
    assert _unmatched_listed((_line("BIG-League"),)) == 1
    assert _unmatched_listed((_line("Rest", player_id=88001),)) == 0
    assert _is_g_league(_line("G-League")) is True
    assert _is_g_league(_line("G League")) is True
    assert _is_g_league(_line("League")) is False


def test_unresolved_name_count_has_no_league_argument() -> None:
    """The numerator counts two method strings. It does not take a league."""
    import inspect

    from app.services.injury_report_monitor import unresolved_name_count

    assert list(inspect.signature(unresolved_name_count).parameters) == ["methods"]
    assert unresolved_name_count([]) == 0
    assert (
        unresolved_name_count(
            [
                "unmatched",
                "ambiguous",
                "exact_team_season",
                "fuzzy_team",
                "held",
                "unmatched_g_league",
                "ambiguous_g_league",
                None,
                "Unmatched",
            ]
        )
        == 2
    )
