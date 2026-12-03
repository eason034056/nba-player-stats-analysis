"""QA for PR 146 (SPO-163). Synthetic ids only.

Alias strings are the keys already stored in ``_ALIASES``. This file does
not call the network, does not read a CDN fixture, and does not embed an
external API body. PDFs, when a test needs one, are drawn by the local
layout helper.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.migrations.runner import upgrade
from app.ml.absence import _unmatched_listed
from app.ml.load import OFFICIAL_ROWS_SQL, OfficialReportRow, load_official_injury_inputs
from app.services.injury_report_ingest import injury_rows_as_of
from app.services.injury_report_names import (
    PlayerCatalog,
    _ALIASES,
    match_report_name,
    report_name_keys,
)
from tests.test_spo151_player_ids import BOS, SEASON, _catalog, _player

# The six pairs this PR added. The key is the folded report name. The value
# is the folded catalog name. Direction is report nickname to catalog spelling.
_NEW_ALIASES: dict[tuple[str, str], tuple[str, str]] = {
    ("bones", "hyland"): ("nahshon", "hyland"),
    ("bub", "carrington"): ("carlton", "carrington"),
    ("david", "jones garcia"): ("david", "jones"),
    ("nigel", "hayes davis"): ("nigel", "hayes"),
    ("kj", "martin"): ("kenyon", "martin"),
    ("cam", "reddish"): ("cameron", "reddish"),
}

_MINUTE = datetime(2024, 1, 15, 22, 30, tzinfo=UTC)


def _printed(first: str, last: str) -> str:
    """``Last, First`` for a folded pair. A two-token last name keeps the hyphen."""
    shown_last = last.title().replace(" ", "-") if " " in last else last.title()
    return f"{shown_last}, {first.title()}"


def test_new_aliases_are_one_way_and_do_not_collide() -> None:
    """Each new key maps to its catalog spelling, and no value is also a key.

    ``report_name_keys`` keeps the printed name as the first key and appends
    the alias. A swapped pair, a dropped printed name, or two keys that share
    a target fails here.
    """
    values = list(_ALIASES.values())
    assert len(values) == len(set(values))
    assert set(_ALIASES.values()).isdisjoint(_ALIASES)
    for source, target in _NEW_ALIASES.items():
        assert _ALIASES[source] == target
        printed = _printed(*source)
        keys = report_name_keys(printed)
        assert len(keys) == 2, printed
        assert (keys[0].first, keys[0].last) == source, printed
        assert (keys[1].first, keys[1].last) == target, printed
        # The catalog spelling is not itself a nickname key.
        assert report_name_keys(_printed(*target))[0] == keys[1]


def test_alias_does_not_override_an_exact_long_form_and_a_pair_is_a_tie() -> None:
    """One long-form player stays that player. Long form plus the target is a tie.

    Two catalog rows that share only the target spelling are a tie as well.
    The id is null. The step does not keep whichever row was inserted first.
    """
    for source, target in _NEW_ALIASES.items():
        printed = _printed(*source)
        long_only = _catalog(_player(1, source[0], source[1], (BOS, SEASON)))
        exact = match_report_name(
            printed, team_id=BOS, season=SEASON, catalog=long_only, g_league=False
        )
        assert exact.bdl_player_id == 1, printed
        assert exact.match_method == "exact_team_season", printed
        assert exact.on_review_list is False

        target_only = _catalog(_player(2, target[0], target[1], (BOS, SEASON)))
        via_alias = match_report_name(
            printed, team_id=BOS, season=SEASON, catalog=target_only, g_league=False
        )
        assert via_alias.bdl_player_id == 2, printed
        assert via_alias.match_method == "exact_team_season", printed

        both = _catalog(
            _player(1, source[0], source[1], (BOS, SEASON)),
            _player(2, target[0], target[1], (BOS, SEASON)),
        )
        tie = match_report_name(
            printed, team_id=BOS, season=SEASON, catalog=both, g_league=False
        )
        assert tie.bdl_player_id is None, printed
        assert tie.match_method == "ambiguous", printed
        assert tie.on_review_list is True

        shared_target = _catalog(
            _player(3, target[0], target[1], (BOS, SEASON)),
            _player(4, target[0], target[1], (BOS, SEASON)),
        )
        shared = match_report_name(
            printed,
            team_id=BOS,
            season=SEASON,
            catalog=shared_target,
            g_league=False,
        )
        assert shared.bdl_player_id is None, printed
        assert shared.match_method == "ambiguous", printed


def test_reverse_alias_does_not_exact_match_the_long_form() -> None:
    """A report of the catalog spelling does not use the alias backwards.

    ``Cam`` / ``Cameron`` and ``KJ`` / ``Kenyon`` still meet the surname
    initial rule, because those pairs share a last name and a first letter.
    The other four reverses have a different folded last name and stay unmatched.
    """
    surname_initial = {("cam", "reddish"), ("kj", "martin")}
    for source, target in _NEW_ALIASES.items():
        catalog = _catalog(_player(1, source[0], source[1], (BOS, SEASON)))
        decision = match_report_name(
            _printed(*target),
            team_id=BOS,
            season=SEASON,
            catalog=catalog,
            g_league=False,
        )
        if source in surname_initial:
            assert decision.match_method == "surname_initial", source
            assert decision.bdl_player_id == 1
        else:
            assert decision.bdl_player_id is None, source
            assert decision.match_method == "unmatched", source


def test_a_team_season_tie_does_not_fall_through_to_a_later_unique_step() -> None:
    """Two same-team players stop the search even when one later step is unique.

    Player 7 also has a membership in another season. A tie that returned
    ``None`` would continue and store 7 as ``exact_other_season``.
    """
    catalog = _catalog(
        _player(7, "Quinn", "Zzebrafi", (BOS, SEASON), (BOS, SEASON - 1)),
        _player(8, "Quinn", "Zzebrafi", (BOS, SEASON)),
    )
    decision = match_report_name(
        "Zzebrafi, Quinn",
        team_id=BOS,
        season=SEASON,
        catalog=catalog,
        g_league=False,
    )
    assert decision.bdl_player_id is None
    assert decision.match_method == "ambiguous"
    assert decision.on_review_list is True
    g_league = match_report_name(
        "Zzebrafi, Quinn",
        team_id=BOS,
        season=SEASON,
        catalog=catalog,
        g_league=True,
    )
    assert g_league.bdl_player_id is None
    assert g_league.match_method == "ambiguous_g_league"
    assert g_league.on_review_list is False


def test_feature_readers_count_a_non_g_league_tie_like_a_miss() -> None:
    """``_unmatched_listed`` counts a null id. It does not read ``match_method``.

    ``OFFICIAL_ROWS_SQL`` does not select ``match_method``, so a loader cannot
    drop ``ambiguous`` on the method string. A count of the method
    ``unmatched`` alone is smaller than ``_unmatched_listed`` once a tie exists.
    ``ambiguous_g_league`` stays out of the feature count when the reason text
    says G League. The frontend tree has no reader of the column.
    """
    at = _MINUTE
    rows = (
        OfficialReportRow("nba", at, 1, BOS, "Zzebrafi, Quinn", None, "Out", "Rest", None, False, False),
        OfficialReportRow("nba", at, 1, BOS, "Doe, Alex", 42, "Out", "Rest", None, False, False),
        OfficialReportRow(
            "nba", at, 1, BOS, "Two, Way", None, "Out", "G League - Two-Way", "G League", False, False
        ),
    )
    assert _unmatched_listed(rows) == 1
    assert "match_method" not in OFFICIAL_ROWS_SQL
    # A rate that counts only the method string ``unmatched`` misses this tie.
    # ``_unmatched_listed`` still counts it, because the id is null.
    methods = ("ambiguous", "exact_team_season", "ambiguous_g_league")
    assert sum(method == "unmatched" for method in methods) == 0
    assert _unmatched_listed(rows) == 1
    frontend = ROOT / "frontend"
    hits: list[str] = []
    for path in frontend.rglob("*"):
        if "node_modules" in path.parts or path.suffix not in {".ts", ".tsx", ".js", ".jsx"}:
            continue
        if "match_method" in path.read_text(encoding="utf-8", errors="ignore"):
            hits.append(str(path.relative_to(frontend)))
    assert hits == []


def test_unmatched_name_rate_alert_is_still_empty() -> None:
    """The hook returns None. Populating methods does not start a rate."""
    from app.services.injury_report_monitor import unmatched_name_rate_alert

    assert unmatched_name_rate_alert(match_method_populated=False) is None
    assert unmatched_name_rate_alert(match_method_populated=True) is None


@pytest_asyncio.fixture
async def db(scratch_conn: asyncpg.Connection) -> asyncpg.Connection:
    applied = await upgrade(scratch_conn)
    assert applied[-1] == "007"
    await scratch_conn.execute(
        """
        INSERT INTO seasons (league, season_start_year, label) VALUES
            ('nba', 2023, '2023-24'),
            ('nba', 2024, '2024-25'),
            ('wnba', 2024, '2024');
        INSERT INTO teams (league, bdl_team_id, abbreviation, full_name) VALUES
            ('nba', 2, 'BOS', 'Boston Celtics'),
            ('nba', 20, 'NYK', 'New York Knicks'),
            ('wnba', 2, 'BOS', 'Synthetic WNBA Boston'),
            ('wnba', 20, 'NYK', 'Synthetic WNBA New York');
        INSERT INTO games (
            league, bdl_game_id, season, date, datetime_utc, status_state,
            season_type, home_team_id, visitor_team_id
        ) VALUES
            ('nba', 701, 2023, '2024-01-15', '2024-01-16 02:00:00+00',
             'scheduled', 'regular_season', 20, 2),
            ('wnba', 701, 2024, '2024-06-15', '2024-06-15 23:00:00+00',
             'scheduled', 'regular_season', 20, 2);
        INSERT INTO players (
            league, bdl_player_id, first_name, last_name, display_name
        ) VALUES
            ('nba', 88001, 'Quinn', 'Zzebrafi', 'Quinn Zzebrafi'),
            ('wnba', 88001, 'Willa', 'Zzebrafi', 'Willa Zzebrafi');
        INSERT INTO player_game_stats (
            league, bdl_stat_id, bdl_game_id, bdl_player_id, bdl_team_id,
            season, date, dnp
        ) VALUES
            ('nba', 9001, 701, 88001, 2, 2023, '2024-01-15', true);
        """
    )
    return scratch_conn


async def _injury_rows(conn: asyncpg.Connection) -> list[dict]:
    found = await conn.fetch(
        """
        SELECT league, report_at, game_date, matchup, team_name, bdl_game_id,
               bdl_team_id, player_raw, bdl_player_id, match_method, status,
               reason, category, previous_status, not_yet_submitted,
               all_players_available
        FROM nba_injury_report_rows
        ORDER BY league, id
        """
    )
    return [dict(row) for row in found]


async def _players(conn: asyncpg.Connection) -> list[dict]:
    found = await conn.fetch(
        """
        SELECT league, bdl_player_id, first_name, last_name, display_name, position
        FROM players
        ORDER BY league, bdl_player_id
        """
    )
    return [dict(row) for row in found]


async def _seed_named(
    conn: asyncpg.Connection,
    *,
    league: str,
    player_raw: str,
    player_id: int | None,
    method: str | None,
    team_id: int = 2,
    team_name: str = "Synthetic Boston",
    game_id: int = 701,
    game_date: date = date(2024, 1, 15),
    reason: str = "Rest",
    category: str | None = None,
) -> None:
    await conn.execute(
        """
        INSERT INTO nba_injury_report_rows (
            league, report_at, game_date, game_time_et, matchup, team_name,
            bdl_game_id, bdl_team_id, player_raw, bdl_player_id, match_method,
            status, reason, category, not_yet_submitted, all_players_available
        ) VALUES (
            $1, $2, $3, '07:00 (ET)', 'BOS@NYK', $11,
            $4, $5, $6, $7, $8, 'Out', $9, $10, false, false
        )
        """,
        league,
        _MINUTE,
        game_date,
        game_id,
        team_id,
        player_raw,
        player_id,
        method,
        reason,
        category,
        team_name,
    )


@pytest.mark.asyncio
async def test_tie_is_stored_on_the_review_list_and_in_the_feature_count(
    db: asyncpg.Connection,
) -> None:
    """A non-G-League tie is ``ambiguous`` with a null id and is listed.

    The G League tie is ``ambiguous_g_league`` and is not listed.
    ``injury_rows_as_of`` returns the method. ``load_official_injury_inputs``
    still counts the null id, because its SQL never reads the method.
    """
    from app.services.injury_report_match import match_report_rows

    await db.execute(
        """
        INSERT INTO players (league, bdl_player_id, first_name, last_name, display_name)
        VALUES ('nba', 88002, 'Quinn', 'Zzebrafi', 'Quinn Zzebrafi');
        INSERT INTO player_game_stats (
            league, bdl_stat_id, bdl_game_id, bdl_player_id, bdl_team_id,
            season, date, dnp
        ) VALUES
            ('nba', 9002, 701, 88002, 2, 2023, '2024-01-15', true);
        """
    )
    await _seed_named(db, league="nba", player_raw="Zzebrafi, Quinn", player_id=None, method=None)
    await _seed_named(
        db,
        league="nba",
        player_raw="Zzebrafi, Quinn",
        player_id=None,
        method=None,
        team_id=20,
        team_name="Synthetic New York",
        reason="G League - Two-Way",
        category="G League",
    )
    from app.services.injury_report_match import catalog_from_database

    catalog = await catalog_from_database(db, "nba")
    review = await match_report_rows(db, league="nba", report_at=_MINUTE, catalog=catalog)
    assert [item.player_raw for item in review] == ["Zzebrafi, Quinn"]
    assert review[0].match_method == "ambiguous"
    stored = await _injury_rows(db)
    by_team = {row["bdl_team_id"]: row for row in stored}
    assert by_team[BOS]["bdl_player_id"] is None
    assert by_team[BOS]["match_method"] == "ambiguous"
    assert by_team[20]["match_method"] == "ambiguous_g_league"
    pit = await injury_rows_as_of(db, 701, as_of=_MINUTE)
    pit_by_team = {row["bdl_team_id"]: row["match_method"] for row in pit}
    assert pit_by_team[BOS] == "ambiguous"
    assert pit_by_team[20] == "ambiguous_g_league"
    loaded, _refreshes = await load_official_injury_inputs(db, league="nba")
    assert loaded is not None
    assert _unmatched_listed(tuple(row for row in loaded if row.bdl_team_id == BOS)) == 1
    assert _unmatched_listed(tuple(row for row in loaded if row.bdl_team_id == 20)) == 0


@pytest.mark.asyncio
async def test_nba_catalog_does_not_include_a_wnba_row(db: asyncpg.Connection) -> None:
    """The same player id in two leagues stays in the league that was asked for."""
    from app.services.injury_report_match import catalog_from_database, rematch_injury_rows

    await _seed_named(
        db,
        league="nba",
        player_raw="Zzebrafi, Quinn",
        player_id=None,
        method=None,
    )
    await _seed_named(
        db,
        league="wnba",
        player_raw="Zzebrafi, Willa",
        player_id=88001,
        method="exact_team_season",
        game_date=date(2024, 6, 15),
    )
    nba = await catalog_from_database(db, "nba")
    wnba = await catalog_from_database(db, "wnba")
    assert {player.first_name for player in nba.players} == {"Quinn"}
    assert {player.first_name for player in wnba.players} == {"Willa"}
    before = await _injury_rows(db)
    await rematch_injury_rows(db, league="nba", catalog=nba, dry_run=False)
    after = await _injury_rows(db)
    wnba_before = next(row for row in before if row["league"] == "wnba")
    wnba_after = next(row for row in after if row["league"] == "wnba")
    assert wnba_after == wnba_before
    nba_after = next(row for row in after if row["league"] == "nba")
    assert nba_after["bdl_player_id"] == 88001
    assert nba_after["match_method"] == "exact_team_season"


class _FetchLog:
    """Forwards one connection and records every ``fetch`` query text."""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn
        self.queries: list[str] = []

    async def fetch(self, query: str, *args: object, **kwargs: object):
        self.queries.append(query)
        return await self._conn.fetch(query, *args, **kwargs)

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


@pytest.mark.asyncio
async def test_catalog_queries_do_not_grow_with_injury_rows(db: asyncpg.Connection) -> None:
    """Building the catalog is two statements, then rematch does not read ``players``."""
    from app.services.injury_report_match import catalog_from_database, rematch_injury_rows

    for index in range(4):
        await _seed_named(
            db,
            league="nba",
            player_raw=f"Synthetic, Player{index}",
            player_id=None,
            method=None,
        )
    logged = _FetchLog(db)
    catalog = await catalog_from_database(logged, "nba")
    catalog_queries = list(logged.queries)
    assert len(catalog_queries) == 2
    assert any("FROM player_game_stats" in query for query in catalog_queries)
    assert any("FROM players" in query for query in catalog_queries)
    logged.queries.clear()
    await rematch_injury_rows(logged, league="nba", catalog=catalog, dry_run=False)  # type: ignore[arg-type]
    assert not any(
        "FROM players" in query or "FROM player_game_stats" in query for query in logged.queries
    )


@pytest.mark.asyncio
async def test_empty_catalog_is_empty_and_a_failed_query_raises(
    db: asyncpg.Connection,
) -> None:
    """Zero players is an empty catalog. A failed select is an exception."""
    from app.services.injury_report_match import catalog_from_database

    await db.execute("DELETE FROM player_game_stats")
    await db.execute("DELETE FROM nba_injury_report_rows")
    await db.execute("DELETE FROM players")
    empty = await catalog_from_database(db, "nba")
    assert empty.players == ()

    class _Boom:
        async def fetch(self, *_args: object, **_kwargs: object):
            raise asyncpg.PostgresError("catalog select failed")

    with pytest.raises(asyncpg.PostgresError, match="catalog select failed"):
        await catalog_from_database(_Boom(), "nba")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_rematch_does_not_downgrade_exact_when_the_catalog_misses_the_player(
    db: asyncpg.Connection,
) -> None:
    """A stored exact id stays when this pass cannot see that player.

    An empty catalog is not evidence the earlier id was wrong. Clearing it
    to ``unmatched`` would wipe every non-held row.
    """
    from app.services.injury_report_match import rematch_injury_rows

    await _seed_named(
        db,
        league="nba",
        player_raw="Zzebrafi, Quinn",
        player_id=88001,
        method="exact_team_season",
    )
    before = await _injury_rows(db)
    report = await rematch_injury_rows(
        db, league="nba", catalog=PlayerCatalog(()), dry_run=False
    )
    after = await _injury_rows(db)
    assert report.updated == 0, (
        f"updated={report.updated} method={after[0]['match_method']} "
        f"id={after[0]['bdl_player_id']}"
    )
    assert after == before


@pytest.mark.asyncio
async def test_rematch_does_not_downgrade_when_the_player_has_no_stat_row(
    db: asyncpg.Connection,
) -> None:
    """A player row with no stat membership is still the stored player.

    ``catalog_from_database`` keeps that player and sets no team. Every
    season step then misses, and the re-match must not null the id.
    """
    from app.services.injury_report_match import catalog_from_database, rematch_injury_rows

    await _seed_named(
        db,
        league="nba",
        player_raw="Zzebrafi, Quinn",
        player_id=88001,
        method="exact_team_season",
    )
    await db.execute("DELETE FROM player_game_stats")
    before = await _injury_rows(db)
    catalog = await catalog_from_database(db, "nba")
    assert any(player.bdl_player_id == 88001 for player in catalog.players)
    report = await rematch_injury_rows(db, league="nba", catalog=catalog, dry_run=False)
    after = await _injury_rows(db)
    assert report.updated == 0, (
        f"updated={report.updated} method={after[0]['match_method']} "
        f"id={after[0]['bdl_player_id']}"
    )
    assert after == before


@pytest.mark.asyncio
async def test_dry_run_snapshots_show_no_write_and_logs_have_no_names(
    db: asyncpg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``--dry-run`` leaves injury rows and ``players`` byte-for-byte.

    The log line and the count text name methods and counts only.
    """
    from app.services.injury_report_match import (
        catalog_from_database,
        format_rematch_counts,
        rematch_injury_rows,
    )

    await _seed_named(
        db,
        league="nba",
        player_raw="Zzebrafi, Quinn",
        player_id=None,
        method=None,
    )
    await _seed_named(
        db,
        league="nba",
        player_raw="Doe, Alex",
        player_id=88001,
        method="held",
    )
    injury_before = await _injury_rows(db)
    players_before = await _players(db)
    catalog = await catalog_from_database(db, "nba")
    with caplog.at_level(logging.INFO, logger="app.services.injury_report_match"):
        report = await rematch_injury_rows(db, league="nba", catalog=catalog, dry_run=True)
    assert report.updated == 0
    assert await _injury_rows(db) == injury_before
    assert await _players(db) == players_before
    text = format_rematch_counts(report.counts)
    assert "exact_team_season=1" in text
    assert "held=1" in text
    blob = text + " ".join(caplog.messages)
    assert "Zzebrafi" not in blob
    assert "Doe" not in blob
    assert "88001" not in blob


@pytest.mark.asyncio
async def test_rematch_second_run_updates_zero_and_null_ids_use_distinct_from(
    db: asyncpg.Connection,
) -> None:
    """A null id changing to a real id is an update. The same values are not.

    ``NULL <> $2`` would skip the first write. ``IS DISTINCT FROM`` does not.
    """
    from app.services.injury_report_match import catalog_from_database, rematch_injury_rows

    await _seed_named(
        db,
        league="nba",
        player_raw="Zzebrafi, Quinn",
        player_id=None,
        method=None,
    )
    catalog = await catalog_from_database(db, "nba")
    first = await rematch_injury_rows(db, league="nba", catalog=catalog, dry_run=False)
    assert first.updated == 1
    stored = (await _injury_rows(db))[0]
    assert stored["bdl_player_id"] == 88001
    assert stored["match_method"] == "exact_team_season"
    second = await rematch_injury_rows(db, league="nba", catalog=catalog, dry_run=False)
    assert second.updated == 0
    assert await _injury_rows(db) == [stored]


@pytest.mark.asyncio
async def test_held_row_keeps_its_id_when_the_catalog_is_empty(db: asyncpg.Connection) -> None:
    """``held`` is counted and is not a candidate for a new method."""
    from app.services.injury_report_match import rematch_injury_rows

    await _seed_named(
        db,
        league="nba",
        player_raw="Doe, Alex",
        player_id=88001,
        method="held",
    )
    before = await _injury_rows(db)
    report = await rematch_injury_rows(db, league="nba", catalog=PlayerCatalog(()), dry_run=False)
    assert report.updated == 0
    assert await _injury_rows(db) == before
    assert report.counts[0].match_method == "held"
    assert report.counts[0].rows == 1


def test_held_skip_and_distinct_from_are_both_in_the_writer() -> None:
    """The loop and the UPDATE each refuse a held row, and NULL is distinct."""
    from app.services import injury_report_match as match_mod

    source = Path(match_mod.__file__).read_text(encoding="utf-8")
    assert "if row[\"match_method\"] == _HELD:" in source
    assert "AND match_method IS DISTINCT FROM 'held'" in match_mod._REMATCH_ROW
    assert "bdl_player_id IS DISTINCT FROM $2" in match_mod._REMATCH_ROW
    assert "OR match_method IS DISTINCT FROM $3" in match_mod._REMATCH_ROW
    assert "if pending and not dry_run:" in source


@pytest.mark.asyncio
async def test_a_failed_update_rolls_the_whole_rematch_back(db: asyncpg.Connection) -> None:
    """The player upsert and the injury updates share one transaction.

    The trigger raises on the unmatched row after the matched row would
    have written. Neither the new player nor the injury change remains.
    """
    from app.services.injury_report_match import rematch_injury_rows

    await db.execute(
        """
        CREATE FUNCTION qa_pr146_fail() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.match_method = 'unmatched' THEN
                RAISE EXCEPTION 'qa forced failure';
            END IF;
            RETURN NEW;
        END $$
        """
    )
    await db.execute(
        """
        CREATE TRIGGER qa_pr146
        BEFORE UPDATE ON nba_injury_report_rows
        FOR EACH ROW EXECUTE FUNCTION qa_pr146_fail()
        """
    )
    await _seed_named(
        db,
        league="nba",
        player_raw="Zzebrafi, Quinn",
        player_id=None,
        method=None,
    )
    await _seed_named(
        db,
        league="nba",
        player_raw="Nobody, Special",
        player_id=None,
        method=None,
        team_id=20,
    )
    before = await _injury_rows(db)
    players_before = await _players(db)
    catalog = _catalog(_player(77001, "Quinn", "Zzebrafi", (2, 2023)))
    with pytest.raises(asyncpg.PostgresError, match="qa forced failure"):
        await rematch_injury_rows(db, league="nba", catalog=catalog, dry_run=False)
    assert await _injury_rows(db) == before
    assert await _players(db) == players_before
    assert await db.fetchval("SELECT count(*) FROM players WHERE bdl_player_id = 77001") == 0


@pytest.mark.asyncio
async def test_module_path_runs_from_the_repository_root(
    db: asyncpg.Connection,
    scratch_dsn: str,
) -> None:
    """``python -m backend.scripts.rematch_injury_reports`` works at the repo root.

    The same command with the working directory ``backend/`` cannot import
    ``backend``. Pytest for this PR is documented from ``backend/``.
    """
    await _seed_named(
        db,
        league="nba",
        player_raw="Zzebrafi, Quinn",
        player_id=None,
        method=None,
    )
    before = await _injury_rows(db)
    env = {
        "PATH": __import__("os").environ.get("PATH", ""),
        "DATABASE_URL": scratch_dsn,
        "PYTHONPATH": "",
    }
    root = subprocess.run(
        [sys.executable, "-m", "backend.scripts.rematch_injury_reports", "--dry-run"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert root.returncode == 0
    assert "dry_run=true" in root.stdout
    assert "updated=0" in root.stdout
    assert "Zzebrafi" not in root.stdout
    assert "Zzebrafi" not in root.stderr
    assert await _injury_rows(db) == before
    nested = subprocess.run(
        [sys.executable, "-m", "backend.scripts.rematch_injury_reports", "--dry-run"],
        cwd=ROOT / "backend",
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert nested.returncode != 0
    assert "No module named 'backend'" in nested.stderr
    assert await _injury_rows(db) == before


def test_connection_failure_does_not_print_the_password() -> None:
    """A bad URL exits 1. The password string is not on stdout or stderr."""
    secret = "qa-pr146-secret"
    env = {
        "PATH": __import__("os").environ.get("PATH", ""),
        "DATABASE_URL": f"postgresql://test:{secret}@127.0.0.1:5441/no_such_db_pr146",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "backend.scripts.rematch_injury_reports", "--dry-run"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert secret not in proc.stdout
    assert secret not in proc.stderr


@pytest.mark.asyncio
async def test_catalog_failure_still_stores_the_fetched_pdf(
    db: asyncpg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A catalog select error must not drop PDFs the fetcher already stored.

    ``match_report_rows`` failures are already caught inside ``ingest_report``.
    The catalog load in ``ingest_fetch_results`` sits outside that handler.
    """
    from app.services.db import db_service
    from app.services.injury_report_ingest import ingest_fetch_results
    from app.services.injury_report_store import LocalInjuryReportStore
    from app.services.injury_report_types import RunReport, Stored
    from tests.test_spo157_qa_review import _b_line, _layout_b, _put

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

    async def _boom(_conn: asyncpg.Connection, _league: str) -> PlayerCatalog:
        raise asyncpg.PostgresError("catalog select failed")

    monkeypatch.setattr(
        "app.services.injury_report_ingest.catalog_from_database",
        _boom,
    )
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
    try:
        await ingest_fetch_results(RunReport((item,), paused=False, requests_made=0))
    except asyncpg.PostgresError as exc:
        pytest.fail(f"catalog failure aborted ingest ({type(exc).__name__})")
    rows = await _injury_rows(db)
    assert len(rows) == 1
    assert rows[0]["player_raw"] == "Zzebrafi, Quinn"
    assert rows[0]["match_method"] is None
