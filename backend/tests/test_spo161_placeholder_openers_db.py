"""SPO-161 flag through the loader and the build_dataset CLI.

Scratch Postgres only. The rows are made up. They are not the real opener
measurement, which stays PENDING.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

from app.ml.build_dataset import main, metadata_path

MIGRATIONS = Path(__file__).resolve().parents[1] / "app" / "migrations"
FILES = ("002_bdl_core.sql", "004_read_layer.sql")
PLAYER = 237
HOME = 14
AWAY = 10
PLACEHOLDER_GAME = 16101
POST_CUTOFF_GAME = 16102
PLACEHOLDER_TIP = datetime(2025, 12, 20, 0, 30, tzinfo=UTC)
POST_TIP = datetime(2026, 1, 21, 0, 30, tzinfo=UTC)


@pytest_asyncio.fixture
async def seeded(scratch_dsn: str) -> str:
    """Scratch database with 002, 004, two games, and mixed odds rows."""
    conn = await asyncpg.connect(scratch_dsn, timeout=5)
    try:
        async with conn.transaction():
            for name in FILES:
                await conn.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
        await _seed(conn)
    finally:
        await conn.close()
    return scratch_dsn


async def _seed(conn: asyncpg.Connection) -> None:
    await conn.execute(
        """
        INSERT INTO seasons (league, season_start_year, label) VALUES
            ('nba', 2025, '2025-26');
        INSERT INTO teams (league, bdl_team_id, abbreviation) VALUES
            ('nba', 14, 'LAL'), ('nba', 10, 'GSW');
        INSERT INTO players (league, bdl_player_id, display_name) VALUES
            ('nba', 237, 'LeBron James');
        """
    )
    await _game(conn, PLACEHOLDER_GAME, date(2025, 12, 20), PLACEHOLDER_TIP)
    await _game(conn, POST_CUTOFF_GAME, date(2026, 1, 20), POST_TIP)
    await _stat(conn, PLACEHOLDER_GAME, 10)
    await _stat(conn, POST_CUTOFF_GAME, 12)
    await _line(conn, PLACEHOLDER_GAME, "draftkings", PLACEHOLDER_TIP, -3, 210)
    await _line(conn, POST_CUTOFF_GAME, "draftkings", POST_TIP - timedelta(hours=3), -4, 220)
    await _line(conn, POST_CUTOFF_GAME, "fanduel", POST_TIP, -99, 300)
    await conn.execute(
        """
        INSERT INTO player_prop_snapshots
            (league, snapshot_kind, bdl_game_id, bdl_player_id, book_key, market,
             market_type, line, over_odds, under_odds, snapshot_at)
        VALUES
            ('nba', 'opening', $1, $2, 'draftkings', 'player_points',
             'over_under', 17.5, -110, -110, $3)
        """,
        PLACEHOLDER_GAME,
        PLAYER,
        PLACEHOLDER_TIP,
    )


async def _game(conn: asyncpg.Connection, game_id: int, on: date, tip: datetime) -> None:
    await conn.execute(
        """
        INSERT INTO games
            (league, bdl_game_id, season, date, datetime_utc, status_state, season_type,
             home_team_id, visitor_team_id)
        VALUES ('nba', $1, 2025, $2, $3, 'final', 'regular_season', $4, $5)
        """,
        game_id,
        on,
        tip,
        HOME,
        AWAY,
    )


async def _stat(conn: asyncpg.Connection, game_id: int, pts: int) -> None:
    await conn.execute(
        """
        INSERT INTO player_game_stats
            (league, bdl_stat_id, bdl_game_id, bdl_player_id, bdl_team_id, season, date,
             dnp, seconds_played, pts, reb, ast, fg3m, stl, blk)
        SELECT 'nba', $1, $2, $3, $4, g.season, g.date, FALSE, 1800, $5, 4, 5, 1, 1, 1
        FROM games g
        WHERE g.league = 'nba' AND g.bdl_game_id = $2
        """,
        game_id * 1000 + PLAYER,
        game_id,
        PLAYER,
        HOME,
        pts,
    )


async def _line(
    conn: asyncpg.Connection,
    game_id: int,
    book: str,
    snapshot_at: datetime,
    spread: float,
    total: float,
) -> None:
    await conn.execute(
        """
        INSERT INTO game_odds_snapshots
            (league, snapshot_kind, bdl_game_id, book_key, snapshot_at,
             spread_home_value, total_value)
        VALUES ('nba', 'opening', $1, $2, $3, $4, $5)
        """,
        game_id,
        book,
        snapshot_at,
        spread,
        total,
    )


def _cell(value: object) -> object:
    import pandas as pd

    if value is None or bool(pd.isna(value)):
        return None
    if hasattr(value, "item"):
        return value.item()
    return value


def _run(argv: list[str]) -> int:
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(main, argv).result()


def _row(frame: object, game_id: int) -> object:
    matched = frame.loc[frame["bdl_game_id"] == game_id]  # type: ignore[index]
    assert len(matched) == 1
    return matched.iloc[0]


@pytest.mark.asyncio
async def test_cli_flag_off_matches_strict_and_flag_on_admits_only_the_placeholder(
    seeded: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Flag off drops the tip stamp. Flag on keeps it only before the era date."""
    import pandas as pd

    monkeypatch.setenv("ML_DATABASE_URL", seeded)
    off_path = tmp_path / "strict.parquet"
    on_path = tmp_path / "flag_on.parquet"
    early_path = tmp_path / "early_cutoff.parquet"
    assert _run(
        ["--dsn-env", "ML_DATABASE_URL", "--seasons", "2025:2025", "--out", str(off_path)]
    ) == 0
    assert _run(
        [
            "--dsn-env",
            "ML_DATABASE_URL",
            "--seasons",
            "2025:2025",
            "--admit-placeholder-openers",
            "--out",
            str(on_path),
        ]
    ) == 0
    assert _run(
        [
            "--dsn-env",
            "ML_DATABASE_URL",
            "--seasons",
            "2025:2025",
            "--admit-placeholder-openers",
            "--placeholder-era-before",
            "2025-12-01",
            "--out",
            str(early_path),
        ]
    ) == 0
    captured = capsys.readouterr()
    blob = captured.out + captured.err
    assert "postgresql://" not in blob
    assert seeded not in blob
    assert "Traceback" not in blob

    off = pd.read_parquet(off_path)
    on = pd.read_parquet(on_path)
    early = pd.read_parquet(early_path)
    assert len(off) == len(on) == len(early) == 2
    off_meta = json.loads(metadata_path(off_path).read_text(encoding="utf-8"))
    on_meta = json.loads(metadata_path(on_path).read_text(encoding="utf-8"))
    early_meta = json.loads(metadata_path(early_path).read_text(encoding="utf-8"))
    assert off_meta["placeholder_openers"]["admit"] is False
    assert on_meta["placeholder_openers"]["admit"] is True
    assert on_meta["placeholder_openers"]["era_before"] == "2026-01-01"
    assert on_meta["placeholder_openers"]["era_source"] == "documented_default"
    assert on_meta["placeholder_openers"]["era_before_needs_confirmation"] is True
    assert on_meta["placeholder_openers"]["tip_tolerance_seconds"] == 0
    assert early_meta["placeholder_openers"]["era_before"] == "2025-12-01"
    assert early_meta["placeholder_openers"]["era_source"] == "cli"
    for text in (
        metadata_path(off_path).read_text(encoding="utf-8"),
        metadata_path(on_path).read_text(encoding="utf-8"),
    ):
        assert "://" not in text

    off_old = _row(off, PLACEHOLDER_GAME)
    on_old = _row(on, PLACEHOLDER_GAME)
    early_old = _row(early, PLACEHOLDER_GAME)
    assert _cell(off_old["opening_books"]) == 0
    assert _cell(off_old["opening_spread_home"]) is None
    assert _cell(on_old["opening_books"]) == 1
    assert float(_cell(on_old["opening_spread_home"])) == -3
    assert float(_cell(on_old["opening_total"])) == 210
    assert _cell(early_old["opening_books"]) == 0
    assert off_old["as_of"] == on_old["as_of"]

    for frame in (off, on, early):
        post = _row(frame, POST_CUTOFF_GAME)
        assert _cell(post["opening_books"]) == 1
        assert float(_cell(post["opening_spread_home"])) == -4
        assert float(_cell(post["opening_total"])) == 220
        for name in (
            "opening_spread_home",
            "opening_total",
            "team_implied_points",
            "opp_implied_points",
        ):
            for value in frame[name].tolist():  # type: ignore[index]
                number = _cell(value)
                if number is None:
                    continue
                assert float(number) != 17.5

    conn = await asyncpg.connect(seeded, timeout=5)
    try:
        assert await conn.fetchval("SELECT count(*) FROM predictions") == 0
        assert await conn.fetchval("SELECT count(*) FROM player_prop_snapshots") == 1
    finally:
        await conn.close()
