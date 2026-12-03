"""Recheck for PR 146 at 8a4c635. Synthetic names only. No network.

An ``exact_other_season`` id stays when the new decision is
``fuzzy_team`` or ``surname_initial``. ``exact_team_season`` and
``exact_season`` may replace it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import asyncpg
import pytest
import pytest_asyncio

from app.migrations.runner import upgrade
from tests.test_spo151_player_ids import _catalog, _player
from tests.test_spo163_injury_name_matching import _rows

_OPEN = frozenset(
    {
        "unmatched",
        "unmatched_g_league",
        "ambiguous",
        "ambiguous_g_league",
        "exact_other_season",
    }
)
_CLOSED = frozenset(
    {
        None,
        "exact_team_season",
        "exact_season",
        "fuzzy_team",
        "surname_initial",
        "held",
    }
)


@pytest_asyncio.fixture
async def db(scratch_conn: asyncpg.Connection) -> asyncpg.Connection:
    applied = await upgrade(scratch_conn)
    assert applied[-1] == "007"
    await scratch_conn.execute(
        """
        INSERT INTO seasons (league, season_start_year, label) VALUES
            ('nba', 2022, '2022-23'),
            ('nba', 2023, '2023-24');
        INSERT INTO teams (league, bdl_team_id, abbreviation, full_name) VALUES
            ('nba', 2, 'BOS', 'Boston Celtics'),
            ('nba', 20, 'NYK', 'New York Knicks');
        INSERT INTO games (
            league, bdl_game_id, season, date, datetime_utc, status_state,
            season_type, home_team_id, visitor_team_id
        ) VALUES (
            'nba', 701, 2023, '2024-01-15', '2024-01-16 02:00:00+00',
            'scheduled', 'regular_season', 20, 2
        );
        INSERT INTO players (
            league, bdl_player_id, first_name, last_name, display_name
        ) VALUES (
            'nba', 88001, 'Quinn', 'Zzebrafi', 'Quinn Zzebrafi'
        );
        """
    )
    return scratch_conn


async def _seed(conn: asyncpg.Connection) -> None:
    await conn.execute("DELETE FROM nba_injury_report_rows")
    await conn.execute(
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


def test_may_replace_opens_exact_other_season_and_keeps_the_closed_methods() -> None:
    """Five methods may take a different id. Six stored methods may not.

    A null stored id is filled. The same id may change method. A clear
    to null is refused for every method, including ``exact_other_season``.
    """
    from app.services.injury_report_match import _REOPENABLE, _may_replace

    assert _REOPENABLE == _OPEN
    assert _OPEN.isdisjoint(_CLOSED)
    for method in _OPEN | _CLOSED:
        assert _may_replace(None, method, 77011, "exact_team_season") is True
        assert _may_replace(None, method, None, "exact_team_season") is True
        assert _may_replace(88001, method, 88001, "exact_team_season") is True
        assert _may_replace(88001, method, None, "exact_team_season") is False
        assert _may_replace(88001, method, 77011, "exact_team_season") is (method in _OPEN)


@pytest.mark.asyncio
async def test_exact_other_season_can_become_a_near_name(
    db: asyncpg.Connection,
) -> None:
    """The exact cross-season person stays in the catalog.

    Fuzzy runs before ``exact_other_season``. ``Quin`` would be
    ``fuzzy_team`` and ``Quentin`` would be ``surname_initial``. Those
    writes are kept. An exact name on this team, or the same name on
    another team this season, replaces 88001 with that id.
    """
    from app.services.injury_report_match import rematch_injury_rows
    from app.services.injury_report_names import match_report_name

    exact = _player(88001, "Quinn", "Zzebrafi", (2, 2022))
    fuzzy = match_report_name(
        "Zzebrafi, Quinn",
        team_id=2,
        season=2023,
        catalog=_catalog(exact, _player(77021, "Quin", "Zzebrafi", (2, 2023))),
        g_league=False,
    )
    assert fuzzy.bdl_player_id == 77021
    assert fuzzy.match_method == "fuzzy_team"
    surname = match_report_name(
        "Zzebrafi, Quinn",
        team_id=2,
        season=2023,
        catalog=_catalog(exact, _player(77031, "Quentin", "Zzebrafi", (2, 2023))),
        g_league=False,
    )
    assert surname.bdl_player_id == 77031
    assert surname.match_method == "surname_initial"

    await _seed(db)
    wrote_fuzzy = await rematch_injury_rows(
        db,
        league="nba",
        catalog=_catalog(exact, _player(77021, "Quin", "Zzebrafi", (2, 2023))),
        dry_run=False,
    )
    assert wrote_fuzzy.updated == 0
    assert wrote_fuzzy.kept[0].rows == 1
    row = (await _rows(db))[0]
    assert row["bdl_player_id"] == 88001
    assert row["match_method"] == "exact_other_season"

    await _seed(db)
    wrote_surname = await rematch_injury_rows(
        db,
        league="nba",
        catalog=_catalog(exact, _player(77031, "Quentin", "Zzebrafi", (2, 2023))),
        dry_run=False,
    )
    assert wrote_surname.updated == 0
    assert wrote_surname.kept[0].rows == 1
    row = (await _rows(db))[0]
    assert row["bdl_player_id"] == 88001
    assert row["match_method"] == "exact_other_season"

    await _seed(db)
    wrote_team = await rematch_injury_rows(
        db,
        league="nba",
        catalog=_catalog(_player(77011, "Quinn", "Zzebrafi", (2, 2023))),
        dry_run=False,
    )
    assert wrote_team.updated == 1
    row = (await _rows(db))[0]
    assert row["bdl_player_id"] == 77011
    assert row["match_method"] == "exact_team_season"

    await _seed(db)
    wrote_season = await rematch_injury_rows(
        db,
        league="nba",
        catalog=_catalog(_player(77012, "Quinn", "Zzebrafi", (20, 2023))),
        dry_run=False,
    )
    assert wrote_season.updated == 1
    row = (await _rows(db))[0]
    assert row["bdl_player_id"] == 77012
    assert row["match_method"] == "exact_season"
