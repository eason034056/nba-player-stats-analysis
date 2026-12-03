"""Write match decisions onto ``nba_injury_report_rows``.

The insert in ``injury_report_ingest`` leaves ``bdl_player_id`` and
``match_method`` null, and its ``DO UPDATE`` does not touch them. This
module fills a null ``match_method`` after that insert. A method that
is already set, including the QA value ``held``, is left alone.

Matched ids are upserted into ``players`` first. The injury row has a
foreign key to that table. Unmatched rows stay, with a null id and a
method name. The review list is the return value. An optional path
receives JSON lines for the non-G-League misses. There is no HTTP route.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import asyncpg

from app.services.injury_report_names import (
    AMBIGUOUS,
    AMBIGUOUS_G_LEAGUE,
    EXACT_OTHER_SEASON,
    EXACT_SEASON,
    EXACT_TEAM_SEASON,
    UNMATCHED,
    UNMATCHED_G_LEAGUE,
    CatalogPlayer,
    PlayerCatalog,
    is_g_league,
    match_report_name,
)

logger = logging.getLogger(__name__)

_OPEN_ROWS = """
SELECT id, game_date, team_name, bdl_game_id, bdl_team_id,
       player_raw, reason, category
FROM nba_injury_report_rows
WHERE league = $1
  AND report_at = $2
  AND player_raw <> ''
  AND match_method IS NULL
ORDER BY id
"""

_GAME_SEASONS = """
SELECT bdl_game_id, season
FROM games
WHERE league = $1 AND bdl_game_id = ANY($2::bigint[])
"""

_STAT_MEMBERSHIPS = """
SELECT bdl_player_id, bdl_team_id, season
FROM player_game_stats
WHERE league = $1
"""

_PLAYER_ROWS = """
SELECT bdl_player_id, first_name, last_name, display_name, position
FROM players
WHERE league = $1
"""

_UPSERT_PLAYER = """
INSERT INTO players (
    league, bdl_player_id, first_name, last_name, display_name, position
) VALUES ($1, $2, $3, $4, $5, $6)
ON CONFLICT (league, bdl_player_id) DO UPDATE SET
    first_name = EXCLUDED.first_name,
    last_name = EXCLUDED.last_name,
    display_name = EXCLUDED.display_name,
    position = EXCLUDED.position
"""

_UPDATE_ROW = """
UPDATE nba_injury_report_rows
SET bdl_player_id = $2,
    match_method = $3
WHERE id = $1
  AND match_method IS NULL
"""

# Every named row, including ones that already have a method. The season
# comes from the game when the row resolved one. ``held`` is not rewritten.
_ALL_NAMED_ROWS = """
SELECT r.id, r.game_date, r.bdl_game_id, r.bdl_team_id,
       r.player_raw, r.reason, r.category,
       r.bdl_player_id, r.match_method, g.season
FROM nba_injury_report_rows r
LEFT JOIN games g
  ON g.league = r.league AND g.bdl_game_id = r.bdl_game_id
WHERE r.league = $1
  AND r.player_raw <> ''
ORDER BY r.id
"""

# Only the two match columns. A held row and an unchanged row match no
# row, so RETURNING is empty and the second run writes nothing.
_REMATCH_ROW = """
UPDATE nba_injury_report_rows
SET bdl_player_id = $2,
    match_method = $3
WHERE id = $1
  AND match_method IS DISTINCT FROM 'held'
  AND (
      bdl_player_id IS DISTINCT FROM $2
      OR match_method IS DISTINCT FROM $3
  )
RETURNING 1
"""

# QA rows keep this method. Re-ingest already leaves it alone.
_HELD = "held"

# The four unresolved methods may take any different non-null id.
_UNRESOLVED = frozenset(
    {UNMATCHED, UNMATCHED_G_LEAGUE, AMBIGUOUS, AMBIGUOUS_G_LEAGUE}
)

# ``exact_other_season`` may change id only for an exact decision.
# Fuzzy and the surname initial run before the cross-season step, so a
# near name must not replace the stored id while that player is still
# in the catalog. A clear to null is always refused.
_EXACT_OTHER_SEASON_UPGRADES = frozenset({EXACT_TEAM_SEASON, EXACT_SEASON})

# Methods that may be reopened at all. ``exact_other_season`` is in this
# set, and ``_EXACT_OTHER_SEASON_UPGRADES`` says which new methods may
# actually replace its id.
_REOPENABLE = _UNRESOLVED | frozenset({EXACT_OTHER_SEASON})


@dataclass(frozen=True)
class RematchCount:
    """How many rows in one season carry one ``match_method`` after a re-match.

    ``season`` is the game's season start year, or the season implied by
    ``game_date`` when the row has no game. ``rows`` is a count.
    """

    season: int
    match_method: str
    rows: int


@dataclass(frozen=True)
class RematchReport:
    """What one re-match pass did.

    ``updated`` is how many injury rows changed ``bdl_player_id`` or
    ``match_method``. A dry run and a second run both report 0.
    ``counts`` is the method each named row would have after the pass.
    ``kept`` counts rows whose stored id this pass refused to clear.
    """

    updated: int
    counts: tuple[RematchCount, ...]
    kept: tuple[RematchCount, ...] = ()


@dataclass(frozen=True)
class UnmatchedName:
    """One non-G-League name the catalog did not take.

    ``player_raw`` is the printed report name. This object is the review
    list. It is not a route.
    """

    report_at: datetime
    team_name: str
    player_raw: str
    match_method: str


async def match_report_rows(
    conn: asyncpg.Connection,
    *,
    league: str,
    report_at: datetime,
    catalog: PlayerCatalog,
    review_path: Path | None = None,
) -> list[UnmatchedName]:
    """Fill null match columns for one league and one report minute.

    Rows whose ``match_method`` is already set are not read. A matched
    id is inserted into ``players`` before the injury row points at it.
    G League misses are updated and are not returned.

    Args:
        conn: An open connection. The caller owns it.
        league: ``nba``.
        report_at: The report minute just stored.
        catalog: The BDL name list for this pass.
        review_path: Append JSON lines here when set. ``None`` writes no file.

    Returns:
        The non-G-League misses, in row id order.
    """
    rows = await conn.fetch(_OPEN_ROWS, league, report_at)
    if not rows:
        return []
    seasons = await _seasons_by_game(conn, league, rows)
    by_id = {player.bdl_player_id: player for player in catalog.players}
    updates: list[tuple[int, int | None, str]] = []
    review: list[UnmatchedName] = []
    for row in rows:
        season = seasons.get(row["bdl_game_id"])
        if season is None:
            season = season_start_year(row["game_date"])
        decision = match_report_name(
            row["player_raw"],
            team_id=row["bdl_team_id"],
            season=season,
            catalog=catalog,
            g_league=is_g_league(row["reason"], row["category"]),
        )
        updates.append((row["id"], decision.bdl_player_id, decision.match_method))
        if decision.on_review_list:
            review.append(
                UnmatchedName(
                    report_at=report_at,
                    team_name=row["team_name"],
                    player_raw=row["player_raw"],
                    match_method=decision.match_method,
                )
            )
    async with conn.transaction():
        matched_ids = {
            player_id
            for _row_id, player_id, _method in updates
            if player_id is not None
        }
        for player_id in sorted(matched_ids):
            player = by_id.get(player_id)
            if player is None:
                continue
            await conn.execute(
                _UPSERT_PLAYER,
                league,
                player.bdl_player_id,
                player.first_name,
                player.last_name,
                _display_name(player),
                player.position,
            )
        for row_id, player_id, method in updates:
            await conn.execute(_UPDATE_ROW, row_id, player_id, method)
    _write_review(review_path, review)
    logger.info(
        "injury_report_match rows=%s review=%s",
        len(updates),
        len(review),
    )
    return review


async def memberships_from_stats(
    conn: asyncpg.Connection, league: str
) -> dict[int, frozenset[tuple[int, int]]]:
    """``(team_id, season)`` pairs already stored in ``player_game_stats``."""
    grouped: dict[int, set[tuple[int, int]]] = {}
    for row in await conn.fetch(_STAT_MEMBERSHIPS, league):
        grouped.setdefault(int(row["bdl_player_id"]), set()).add(
            (int(row["bdl_team_id"]), int(row["season"]))
        )
    return {player_id: frozenset(pairs) for player_id, pairs in grouped.items()}


async def catalog_from_database(conn: asyncpg.Connection, league: str) -> PlayerCatalog:
    """Names and stat teams already in Postgres. No network call.

    A player with a null ``first_name`` uses the last space in
    ``display_name`` as the split. There is no current team here: the
    ``players`` table does not store one. Pass ``/v1/players`` pages to
    ``catalog_from_player_pages`` when a rookie has no stat row yet.
    """
    memberships = await memberships_from_stats(conn, league)
    players: list[CatalogPlayer] = []
    for row in await conn.fetch(_PLAYER_ROWS, league):
        first = row["first_name"] if isinstance(row["first_name"], str) else ""
        last = row["last_name"] if isinstance(row["last_name"], str) else ""
        if not first or not last:
            split = _split_display(row["display_name"] or "")
            if split is None:
                continue
            first, last = split
        player_id = int(row["bdl_player_id"])
        players.append(
            CatalogPlayer(
                bdl_player_id=player_id,
                first_name=first,
                last_name=last,
                position=row["position"] if isinstance(row["position"], str) else None,
                memberships=memberships.get(player_id, frozenset()),
                current_team_id=None,
                draft_year=None,
            )
        )
    return PlayerCatalog(tuple(players))


def season_start_year(game_date: date) -> int:
    """NBA season start year for a calendar date.

    October begins the next season. A January game still belongs to the
    season that started the previous October. This is the fallback when
    the row has no resolved game.
    """
    if game_date.month >= 10:
        return game_date.year
    return game_date.year - 1


def format_rematch_counts(
    counts: tuple[RematchCount, ...],
    kept: tuple[RematchCount, ...] = (),
) -> str:
    """One line per season, methods in name order. The text has no player name.

    An empty ``counts`` and empty ``kept`` is the line ``rows=0``. A
    season is printed as ``2024-25``, then ``method=rows`` pairs
    separated by spaces. ``kept=N`` is appended when this pass refused
    to clear a stored player id.
    """
    if not counts and not kept:
        return "rows=0"
    grouped: dict[int, list[RematchCount]] = {}
    for item in counts:
        grouped.setdefault(item.season, []).append(item)
    kept_by_season = {item.season: item.rows for item in kept}
    lines: list[str] = []
    for season in sorted(set(grouped) | set(kept_by_season)):
        parts = [
            f"{item.match_method}={item.rows}"
            for item in sorted(
                grouped.get(season, []), key=lambda item: item.match_method
            )
        ]
        kept_n = kept_by_season.get(season, 0)
        if kept_n:
            parts.append(f"kept={kept_n}")
        label = f"{season}-{(season + 1) % 100:02d}"
        lines.append(f"{label} {' '.join(parts)}")
    return "\n".join(lines)


def _may_replace(
    stored_id: int | None,
    stored_method: str | None,
    new_id: int | None,
    new_method: str | None,
) -> bool:
    """True when the new decision may be written on this row.

    A null ``stored_id`` is filled. A non-null stored id is never
    replaced by null. The same id may change method. A different id is
    written when ``stored_method`` is one of the four unresolved
    methods. ``exact_other_season`` may change id only when
    ``new_method`` is ``exact_team_season`` or ``exact_season``.
    """
    if stored_id is None:
        return True
    if new_id is None:
        return False
    if new_id == stored_id:
        return True
    if stored_method in _UNRESOLVED:
        return True
    if stored_method == EXACT_OTHER_SEASON:
        return new_method in _EXACT_OTHER_SEASON_UPGRADES
    return False


async def rematch_injury_rows(
    conn: asyncpg.Connection,
    *,
    league: str,
    catalog: PlayerCatalog,
    dry_run: bool = False,
) -> RematchReport:
    """Set ``bdl_player_id`` and ``match_method`` on rows that are already stored.

    ``rematch_injury_rows`` reads every named injury row for ``league``.
    A row whose ``match_method`` is ``held`` is counted and not updated.
    Any other row is matched again. A stored non-null id is kept when
    this pass would clear it or replace it with a different player,
    unless the stored method is unresolved, or it is ``exact_other_season``
    and the new method is ``exact_team_season`` or ``exact_season``. A
    fuzzy or initial near-name does not replace a cross-season id. A
    refused row is counted as ``kept``. A null id is filled. The same
    id may change method.
    ``dry_run`` true does not update and does not insert into ``players``.
    A second call updates nothing, because the stored values already
    equal the decisions that this pass is allowed to write.

    Args:
        conn: An open connection. The caller owns it.
        league: ``nba``.
        catalog: The BDL name list for this pass. Built once by the caller.
        dry_run: When true, return the counts and write nothing.

    Returns:
        How many injury rows changed, and the method counts by season.
    """
    rows = await conn.fetch(_ALL_NAMED_ROWS, league)
    by_id = {player.bdl_player_id: player for player in catalog.players}
    tallies: dict[tuple[int, str], int] = {}
    kept: dict[int, int] = {}
    pending: list[tuple[int, int | None, str]] = []
    for row in rows:
        if row["season"] is None:
            season = season_start_year(row["game_date"])
        else:
            season = int(row["season"])
        if row["match_method"] == _HELD:
            tallies[(season, _HELD)] = tallies.get((season, _HELD), 0) + 1
            continue
        decision = match_report_name(
            row["player_raw"],
            team_id=row["bdl_team_id"],
            season=season,
            catalog=catalog,
            g_league=is_g_league(row["reason"], row["category"]),
        )
        method = decision.match_method
        stored_id = row["bdl_player_id"]
        stored_method = row["match_method"]
        if not _may_replace(
            stored_id, stored_method, decision.bdl_player_id, method
        ):
            if isinstance(stored_method, str):
                tallies[(season, stored_method)] = (
                    tallies.get((season, stored_method), 0) + 1
                )
            kept[season] = kept.get(season, 0) + 1
            continue
        tallies[(season, method)] = tallies.get((season, method), 0) + 1
        if stored_id != decision.bdl_player_id or stored_method != method:
            pending.append((row["id"], decision.bdl_player_id, method))
    updated = 0
    if pending and not dry_run:
        async with conn.transaction():
            matched_ids = {
                player_id for _row_id, player_id, _method in pending if player_id is not None
            }
            for player_id in sorted(matched_ids):
                player = by_id.get(player_id)
                if player is None:
                    continue
                await conn.execute(
                    _UPSERT_PLAYER,
                    league,
                    player.bdl_player_id,
                    player.first_name,
                    player.last_name,
                    _display_name(player),
                    player.position,
                )
            for row_id, player_id, method in pending:
                wrote = await conn.fetch(_REMATCH_ROW, row_id, player_id, method)
                updated += len(wrote)
    counts = tuple(
        RematchCount(season, method, total)
        for (season, method), total in sorted(tallies.items())
    )
    kept_counts = tuple(
        RematchCount(season, "kept", total) for season, total in sorted(kept.items())
    )
    logger.info(
        "injury_report_rematch rows=%s updated=%s kept=%s dry_run=%s",
        len(rows),
        updated,
        sum(item.rows for item in kept_counts),
        dry_run,
    )
    return RematchReport(updated=updated, counts=counts, kept=kept_counts)


async def _seasons_by_game(
    conn: asyncpg.Connection,
    league: str,
    rows: list[asyncpg.Record],
) -> dict[int, int]:
    game_ids = [row["bdl_game_id"] for row in rows if row["bdl_game_id"] is not None]
    if not game_ids:
        return {}
    found = await conn.fetch(_GAME_SEASONS, league, game_ids)
    return {int(row["bdl_game_id"]): int(row["season"]) for row in found}


def _display_name(player: CatalogPlayer) -> str:
    return " ".join(part for part in (player.first_name, player.last_name) if part)


def _split_display(display_name: str) -> tuple[str, str] | None:
    """Last space splits a display name. One token is not a first and a last."""
    text = display_name.strip()
    if " " not in text:
        return None
    first, last = text.rsplit(" ", 1)
    if not first or not last:
        return None
    return first, last


def _write_review(path: Path | None, review: list[UnmatchedName]) -> None:
    """Append one JSON object per miss. Names are not logged."""
    if path is None or not review:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for entry in review:
            handle.write(
                json.dumps(
                    {
                        "report_at": entry.report_at.isoformat(),
                        "team_name": entry.team_name,
                        "player_raw": entry.player_raw,
                        "match_method": entry.match_method,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
