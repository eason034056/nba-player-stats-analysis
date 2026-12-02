"""
test_spo138_qa_pr138.py - edge cases for the opening odds and props backfill.

HTTP answers come from the recorded captures under tests/fixtures/bdl.
Nothing here calls BALLDONTLIE. The database is the scratch database from conftest.
"""

from __future__ import annotations

import copy
import logging
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import format_datetime
from pathlib import Path

import asyncpg
import httpx
import pytest
import pytest_asyncio

import app.backfill.opening as opening
from app.backfill import cli
from app.backfill.opening import (
    DATA_ODDS,
    run_opening,
    write_opening_odds_page,
    write_opening_props_page,
)
from app.migrations.runner import upgrade
from app.services.bdl_client import BdlClient
from app.services.bdl_props_adapter import PROP_TYPE_TO_MARKET
from tests.backfill_support import InstantClock
from tests.test_spo138_opening_backfill import (
    _client,
    _games_on,
    _load,
    _odds_count,
    _seed_games,
    _seed_players,
)

TODAY = datetime(2026, 11, 28).date()
DSN_ENV = "SPO138_QA_PR138_DSN"
ODDS_PRICE_COLUMNS = (
    "spread_home_odds",
    "spread_away_odds",
    "moneyline_home_odds",
    "moneyline_away_odds",
    "total_over_odds",
    "total_under_odds",
)
ODDS_LINE_COLUMNS = ("spread_home_value", "spread_away_value", "total_value")


@pytest_asyncio.fixture
async def db(scratch_conn: asyncpg.Connection) -> asyncpg.Connection:
    """Apply the shipped migrations to one empty scratch database."""
    await upgrade(scratch_conn)
    return scratch_conn


def _book_keys(rows: list[asyncpg.Record]) -> set[str]:
    return {row["book_key"] for row in rows}


def _kept_pairs(rows: list[dict], books: set[str], game_ids: set[int]) -> set[tuple[int, str]]:
    """Game and vendor pairs the writer is supposed to insert."""
    return {
        (row["game_id"], row["vendor"])
        for row in rows
        if row["vendor"] in books and row["game_id"] in game_ids
    }


async def _stored_pairs(conn: asyncpg.Connection) -> set[tuple[int, str]]:
    found = await conn.fetch("SELECT bdl_game_id, book_key FROM game_odds_snapshots")
    return {(row["bdl_game_id"], row["book_key"]) for row in found}


class _SplitOdds:
    """Page one, then the cursor page, both sliced from one recorded body."""

    def __init__(self, first: dict, second: dict, *, fail_second: bool) -> None:
        self.first = first
        self.second = second
        self.fail_second = fail_second
        self.seen: list[str | None] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        cursor = request.url.params.get("cursor")
        self.seen.append(cursor)
        if cursor is not None:
            if self.fail_second:
                return httpx.Response(400, content=b"")
            body = self.second
        else:
            body = self.first
        return httpx.Response(
            body["status"],
            json=body["response"],
            headers=body["rate_headers"],
        )


def _recorded_page(recorded: dict, rows: list[dict], cursor: int | None) -> dict:
    """One response object built from a recorded body and a slice of its rows."""
    meta = {"per_page": recorded["response"]["meta"]["per_page"]}
    if cursor is not None:
        meta["next_cursor"] = cursor
    return {
        "status": recorded["status"],
        "rate_headers": recorded["rate_headers"],
        "response": {"data": rows, "meta": meta},
    }


@pytest.mark.asyncio
async def test_insert_failure_leaves_no_rows_and_no_checkpoint(
    db: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash inside the page transaction keeps the shard unstarted.

    The rerun inserts each kept row once. A checkpoint committed before
    that insert would make the rerun skip the shard and lose the rows.
    """
    games = _games_on("games_hist_dates3.json", "2024-11-20")
    await _seed_games(db, games)
    rows = _load("odds_opening_2024-11-20.json")["response"]["data"]
    books = _book_keys(await db.fetch("SELECT book_key FROM books WHERE league = 'nba'"))
    expected = _kept_pairs(rows, books, {game["id"] for game in games})
    assert expected
    # asyncpg Connection.executemany is read-only, so the insert is broken
    # by replacing the statement. A checkpoint committed earlier would remain.
    monkeypatch.setattr(
        opening, "_INSERT_ODDS", "INSERT INTO game_odds_snapshots (not_a_column) VALUES (1)"
    )
    with pytest.raises(asyncpg.PostgresError):
        await write_opening_odds_page(
            db, league="nba", season=2024, game_date=datetime(2024, 11, 20).date(),
            rows=rows, next_cursor=None,
        )
    assert await _odds_count(db) == 0
    assert await db.fetchval(
        "SELECT count(*) FROM bdl_backfill_checkpoints WHERE data_type = 'opening_odds'"
    ) == 0

    monkeypatch.undo()
    wrote = await write_opening_odds_page(
        db, league="nba", season=2024, game_date=datetime(2024, 11, 20).date(),
        rows=rows, next_cursor=None,
    )
    assert wrote.written == len(expected)
    assert await _stored_pairs(db) == expected
    again = await write_opening_odds_page(
        db, league="nba", season=2024, game_date=datetime(2024, 11, 20).date(),
        rows=rows, next_cursor=None,
    )
    assert again.written == 0
    assert await _stored_pairs(db) == expected


@pytest.mark.asyncio
async def test_crash_between_odds_pages_then_resume_keeps_every_row(db: asyncpg.Connection) -> None:
    """Page one is committed, the cursor page fails, and the rerun finishes it.

    The second run asks for the saved cursor and does not ask for page one.
    Stored pairs are the kept rows from both slices, each once.
    """
    games = _games_on("games_hist_dates.json", "2026-03-10")
    await _seed_games(db, games)
    recorded = _load("odds_opening_2026-03-10.json")
    rows = recorded["response"]["data"]
    cursor = recorded["response"]["meta"]["next_cursor"]
    assert isinstance(cursor, int)
    midpoint = len(rows) // 2
    first_rows = rows[:midpoint]
    second_rows = rows[midpoint:]
    books = _book_keys(await db.fetch("SELECT book_key FROM books WHERE league = 'nba'"))
    game_ids = {game["id"] for game in games}
    first_kept = _kept_pairs(first_rows, books, game_ids)
    second_kept = _kept_pairs(second_rows, books, game_ids)
    assert first_kept and second_kept and first_kept.isdisjoint(second_kept)
    first = _recorded_page(recorded, first_rows, cursor)
    second = _recorded_page(recorded, second_rows, None)
    cursor_text = str(cursor)

    stopped = _SplitOdds(first, second, fail_second=True)
    client = _client(stopped)
    try:
        with pytest.raises(Exception):
            async for _report in run_opening(
                db, client, league="nba", data_type=DATA_ODDS, seasons=[2025],
                restart=frozenset(), current=2026,
            ):
                pass
    finally:
        await client.aclose()

    assert stopped.seen[0] is None
    assert cursor_text in stopped.seen
    assert await _stored_pairs(db) == first_kept
    saved = await db.fetchval(
        """
        SELECT cursor FROM bdl_backfill_checkpoints
        WHERE data_type = 'opening_odds' AND shard_key = '2026-03-10'
        """
    )
    assert saved == cursor_text

    again = _SplitOdds(first, second, fail_second=False)
    client = _client(again)
    try:
        reports = [
            report
            async for report in run_opening(
                db, client, league="nba", data_type=DATA_ODDS, seasons=[2025],
                restart=frozenset(), current=2026,
            )
        ]
    finally:
        await client.aclose()

    assert again.seen
    assert all(item == cursor_text for item in again.seen)
    assert reports[0].passed
    assert await _stored_pairs(db) == first_kept | second_kept
    assert await _odds_count(db) == len(first_kept | second_kept)


@pytest.mark.asyncio
async def test_null_and_missing_opened_at_store_a_null_snapshot(db: asyncpg.Connection) -> None:
    """A null opened_at and a row with the key absent are stored with snapshot_at null."""
    games = _games_on("games_hist_dates3.json", "2024-11-20")
    await _seed_games(db, games)
    source = _load("odds_opening_2024-11-20.json")["response"]["data"]
    null_row = copy.deepcopy(source[0])
    missing_row = copy.deepcopy(source[1])
    assert null_row["game_id"] != missing_row["game_id"]
    null_row["opened_at"] = None
    del missing_row["opened_at"]

    result = await write_opening_odds_page(
        db, league="nba", season=2024, game_date=datetime(2024, 11, 20).date(),
        rows=[null_row, missing_row], next_cursor=None,
    )

    assert result.written == 2
    assert result.skips.missing_game == 0
    stored = await db.fetch(
        "SELECT bdl_game_id, snapshot_at, source_updated_at FROM game_odds_snapshots ORDER BY bdl_game_id"
    )
    assert {row["bdl_game_id"] for row in stored} == {null_row["game_id"], missing_row["game_id"]}
    assert {row["snapshot_at"] for row in stored} == {None}
    assert {row["source_updated_at"] for row in stored} == {None}


@pytest.mark.asyncio
async def test_odds_for_a_game_missing_from_games_are_skipped(db: asyncpg.Connection) -> None:
    """A recorded line whose game was not seeded is a missing_game skip, not a row."""
    games = _games_on("games_hist_dates3.json", "2024-11-20")
    rows = _load("odds_opening_2024-11-20.json")["response"]["data"]
    present = next(game for game in games if game["id"] == rows[0]["game_id"])
    await _seed_games(db, [present])
    absent = sum(1 for row in rows if row["game_id"] != present["id"])
    assert absent > 0

    result = await write_opening_odds_page(
        db, league="nba", season=2024, game_date=datetime(2024, 11, 20).date(),
        rows=rows, next_cursor=None,
    )

    assert result.skips.missing_game == absent
    assert result.skips.unknown_book == 0
    assert result.written == 1
    assert await _stored_pairs(db) == {(present["id"], rows[0]["vendor"])}


@pytest.mark.asyncio
async def test_american_prices_are_stored_verbatim(db: asyncpg.Connection) -> None:
    """Game and prop prices stay the recorded American integers, sign included.

    The opening writer does not convert those prices to a probability or a vig.
    """
    source = Path(opening.__file__).read_text()
    assert "american_to_prob" not in source
    assert "calculate_vig" not in source
    assert "devig(" not in source
    columns = {
        row["column_name"]
        for row in await db.fetch(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_name IN ('game_odds_snapshots', 'player_prop_snapshots')
            """
        )
    }
    assert "vig" not in columns
    assert not any("prob" in name for name in columns)

    games = _games_on("games_hist_dates3.json", "2024-11-20")
    await _seed_games(db, games)
    odds_rows = _load("odds_opening_2024-11-20.json")["response"]["data"]
    await write_opening_odds_page(
        db, league="nba", season=2024, game_date=datetime(2024, 11, 20).date(),
        rows=odds_rows, next_cursor=None,
    )
    by_pair = {(row["game_id"], row["vendor"]): row for row in odds_rows}
    stored_odds = await db.fetch(
        """
        SELECT bdl_game_id, book_key, snapshot_at, source_updated_at,
               spread_home_value, spread_away_value, total_value,
               spread_home_odds, spread_away_odds,
               moneyline_home_odds, moneyline_away_odds,
               total_over_odds, total_under_odds
        FROM game_odds_snapshots
        """
    )
    signs: list[int] = []
    for stored in stored_odds:
        src = by_pair[(stored["bdl_game_id"], stored["book_key"])]
        for column in ODDS_PRICE_COLUMNS:
            assert stored[column] == src[column]
            if isinstance(stored[column], int):
                signs.append(stored[column])
        for column in ODDS_LINE_COLUMNS:
            assert stored[column] == Decimal(src[column])
        assert stored["source_updated_at"] is None
    assert any(price < 0 for price in signs)
    assert any(price > 0 for price in signs)

    game = next(item for item in games if item["id"] == 15907655)
    prop_rows = _load("props_opening_15907655_2024-11-20.json")["response"]["data"]
    await _seed_players(db, {row["player_id"] for row in prop_rows})
    await write_opening_props_page(db, league="nba", season=2024, game_id=game["id"], rows=prop_rows)
    prices: dict[tuple, set[tuple]] = {}
    for row in prop_rows:
        market_key = PROP_TYPE_TO_MARKET.get(row.get("prop_type"))
        if market_key is None:
            continue
        market = row["market"]
        line = Decimal(str(row["line_value"]))
        if market.get("type") == "milestone":
            triple = (None, None, market.get("odds"))
        else:
            triple = (market.get("over_odds"), market.get("under_odds"), None)
        prices.setdefault((row["player_id"], row["vendor"], market_key, line), set()).add(triple)
    stored_props = await db.fetch(
        """
        SELECT bdl_player_id, book_key, market, line, over_odds, under_odds, milestone_odds
        FROM player_prop_snapshots
        """
    )
    assert stored_props
    prop_signs: list[int] = []
    for stored in stored_props:
        key = (stored["bdl_player_id"], stored["book_key"], stored["market"], stored["line"])
        wanted = (stored["over_odds"], stored["under_odds"], stored["milestone_odds"])
        assert wanted in prices[key]
        for price in wanted:
            if isinstance(price, int):
                prop_signs.append(price)
    assert any(price < 0 for price in prop_signs)
    assert any(price > 0 for price in prop_signs)


async def _retry_sleeps(header: str, reset_in: int) -> list[float]:
    """One 429 with ``header``, then the recorded 2024-11-20 odds body."""
    odds = _load("odds_opening_2024-11-20.json")
    clock = InstantClock()
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.now += seconds

    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                429,
                content=b"",
                headers={
                    "Retry-After": header,
                    "x-ratelimit-limit": "500",
                    "x-ratelimit-remaining": "100",
                    "x-ratelimit-reset": str(int(clock.now + reset_in)),
                },
            )
        return httpx.Response(200, json=odds["response"], headers=odds["rate_headers"])

    client = BdlClient(
        api_key="unit-test-backfill-key",
        redis=__import__("fakeredis").aioredis.FakeRedis(decode_responses=True),
        rate_limit_per_min=500,
        rate_limit_ceiling=500,
        transport=httpx.MockTransport(handler),
        sleep=sleep,
        clock=clock.time,
    )
    try:
        body = await client.list_opening_odds(dates=["2024-11-20"])
    finally:
        await client.aclose()
    assert body["data"]
    assert calls["n"] == 2
    return sleeps


@pytest.mark.asyncio
async def test_retry_after_http_date_beats_the_reset() -> None:
    """A future HTTP-date Retry-After is the wait, not the longer reset."""
    base = InstantClock().now
    header = format_datetime(datetime.fromtimestamp(base + 12, tz=timezone.utc))
    sleeps = await _retry_sleeps(header, 30)
    assert len(sleeps) == 1
    assert sleeps[0] == pytest.approx(12, abs=1)
    assert sleeps[0] < 20


@pytest.mark.asyncio
async def test_retry_after_non_integer_uses_the_reset() -> None:
    """A Retry-After that is not a delay or an HTTP date falls through to the reset."""
    sleeps = await _retry_sleeps("not-a-delay", 30)
    assert sleeps == [30.0]


def test_secret_filter_redacts_authorization_and_api_key_query(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """The CLI filter removes the key from an Authorization value and from api_key=."""
    api_key = "key-must-not-leak"
    dsn = "postgresql://nba:pw-must-not-leak@127.0.0.1:1/nba_history"
    url = f"https://api.balldontlie.io/nba/v2/odds/opening?dates[]=2024-11-20&api_key={api_key}"

    async def loud_connect(_dsn: str, **_kwargs: object) -> None:
        logging.getLogger("app.backfill.opening").warning(
            "Authorization: %s fetched %s", api_key, url
        )
        raise RuntimeError("connect failed")

    monkeypatch.setattr(cli.asyncpg, "connect", loud_connect)
    monkeypatch.setenv(DSN_ENV, dsn)
    monkeypatch.setenv("BALLDONTLIE_API_KEY", api_key)
    caplog.set_level(logging.DEBUG)

    code = cli.main(
        ["2024", "--data", "opening_odds", "--dsn-env", DSN_ENV, "--verbose"],
        today=TODAY,
    )

    text = caplog.text + capsys.readouterr().out + capsys.readouterr().err
    assert code == 1
    assert api_key not in text
    assert "pw-must-not-leak" not in text
    assert "Authorization:" in text
    assert "api_key=***" in text
