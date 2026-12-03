"""Export one Parquet row per ``player_game_stats`` row.

Run from ``backend/``::

    python -m app.ml.build_dataset \\
        --dsn-env ML_DATABASE_URL \\
        --seasons 2015:2025 \\
        --hours-before-tip 3 \\
        --out player_games.parquet

``--seasons START:END`` is inclusive: 2015 and 2025 are both written.
``--hours-before-tip`` defaults to 3. The DSN is the value of the named
environment variable and is never printed.

History loaded for features starts the season before ``START``, so the
first output season is not cut off. Opening game odds for those seasons
are aggregated at the same T (median home spread, median total, implied
points). Absence features use that same T. They stay NULL on a pregame row
when injury coverage is unknown, so a missing injury feed is not stored as
zero. When ``nba_injury_report_rows`` exists, ``source='reported'`` reads
those rows at the same T instead of ``injury_snapshots``. A row that used
box-score absence or ``game_lineups.starter`` has ``info_source = standin``.
The file next to the Parquet is
``<file>.meta.json`` (``player_games.parquet`` -> ``player_games.meta.json``).

``--absence-source`` defaults to ``reported``. ``actual`` writes the same
columns from the box-score stand-in (``info_source = standin``) and leaves
the official count columns empty. The metadata note follows that source:
``reported`` keeps the existing sentence, and ``actual`` says the minute
and share columns are filled. The default column list does not change.

``--admit-placeholder-openers`` defaults off. Off keeps the strict rule:
an opening game-odds row counts only when ``snapshot_at <= T``. On also
keeps an opening row stamped exactly at tip when ``games.date`` is strictly
before ``--placeholder-era-before`` (default ``2026-01-01``, unconfirmed).
That flag never admits a prop row.

``--include-prop-lines`` defaults off. Off leaves the Parquet columns
unchanged and does not query ``player_prop_snapshots``. On adds one column
per catalog market, ``prop_line_<market>``. A snapshot counts when
``snapshot_at <= T``, the same comparison game odds use. Exactly T is in.
A snapshot after T is out. ``--exclude-props-at-T`` defaults off and drops
only the equal instant. The placeholder flag does not apply to those columns.

``assert_multiseason_line_free_span`` is the SPO-168 read gate. It accepts
only 2020 through 2025, which is 2020-21 through 2025-26. Season 2026 is
2026-27 and raises. ``export_dataset`` does not call this gate, so a test
can still assemble one 2026 row to check the injury clock. The multi-season
trainer calls the gate before it builds a fold.

This command does not write ``predictions`` and does not create a feature
table. It is not imported by the API.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from app.ml.absence import (
    ABSENCE_FEATURE_COLUMNS,
    COVERAGE_COVERED,
    COVERAGE_UNKNOWN,
    INFO_PREGAME,
    INFO_STANDIN,
    NBA,
    OFFICIAL_COUNT_COLUMNS,
    SOURCE_ACTUAL,
    SOURCE_REPORTED,
    STARTER_GAME_LINEUPS,
    TEAM_READY,
    AbsenceIndex,
    OfficialTeamRead,
    TeamAbsences,
    absence_feature_values,
    absence_features_known,
    blank_official_counts,
    coverage_note,
    null_absence_features,
    official_columns_for_player,
    official_player_status,
    opponent_team,
    own_injury_status,
    read_official_team,
    rows_for_final_scores,
    starter_for_player,
    team_absences,
)
from app.ml.asof import DEFAULT_HOURS_BEFORE_TIP, T_RULE, prediction_instant
from app.ml.baseline import EXCLUDED_SEASON
from app.ml.features import COUNT_COLUMNS, features_for_target, form_column_names
from app.ml.game_odds import (
    MEASUREMENT_SQL,
    MEASUREMENT_STATUS,
    ODDS_COLUMNS,
    ODDS_COUNT_COLUMNS,
    ODDS_VALUE_COLUMNS,
    OPENING_ODDS_LIMITATION,
    opening_odds_features,
)
from app.ml.labels import label_column_names, pivot_labels
from app.ml.load import (
    ActualRecord,
    GameOddsRecord,
    GameRecord,
    InjuryRecord,
    LineupRecord,
    LoadError,
    OfficialRefresh,
    OfficialReportRow,
    ProjectedStarterRow,
    StatRecord,
    connect_readonly,
    dsn_from_env,
    injury_coverage_status,
    load_feature_rows,
    load_injuries,
    load_labels,
    load_lineups,
    load_official_injury_inputs,
    load_opening_game_odds,
    load_projected_starters,
    load_span,
    output_span,
    sanitize_error,
)
from app.ml.placeholder_openers import (
    DEFAULT_PLACEHOLDER_ERA_BEFORE,
    placeholder_metadata,
)
from app.ml.prop_lines import (
    PropSnapshot,
    prop_book_quote_values,
    prop_book_quotes_column_names,
    prop_line_column_names,
    prop_line_feature_values,
    prop_over_odds_column,
    prop_price_column_names,
    prop_price_feature_values,
)
from app.ml.sources import absence_source_names, feature_source_names

logger = logging.getLogger(__name__)

INFO_SOURCE = INFO_PREGAME
_REPO_ROOT = Path(__file__).resolve().parents[3]

IDENTITY_COLUMNS = (
    "league",
    "season",
    "date",
    "bdl_game_id",
    "bdl_player_id",
    "bdl_team_id",
    "season_type",
    "is_home",
    "info_source",
    "as_of",
    "tip_fallback",
)

OUTPUT_COLUMNS = (
    IDENTITY_COLUMNS
    + COUNT_COLUMNS
    + form_column_names()
    + ODDS_COLUMNS
    + ABSENCE_FEATURE_COLUMNS
    + ("is_starter", "player_injury_status")
    + OFFICIAL_COUNT_COLUMNS
    + label_column_names()
)

INT_COLUMNS = (
    "season",
    "bdl_game_id",
    "bdl_player_id",
    "bdl_team_id",
    "n_prev_games",
    "n_played_prev",
    "dnp_last_10",
    "dnp_last_10_window",
    "days_rest",
) + ODDS_COUNT_COLUMNS + OFFICIAL_COUNT_COLUMNS + label_column_names()
FLOAT_COLUMNS = form_column_names() + ODDS_VALUE_COLUMNS + ABSENCE_FEATURE_COLUMNS
NULLABLE_BOOL_COLUMNS = ("is_home", "is_back_to_back", "is_starter")
PROP_LINE_RULE = (
    "Off: prop lines are not columns and player_prop_snapshots is not read. "
    "On: one column per catalog market, the median book line whose snapshot_at "
    "is <= T, the same comparison as game odds. Exactly T is in. "
    "A snapshot after T is out. --exclude-props-at-T drops the equal instant. "
    "The placeholder-opener flag does not admit prop rows."
)


def output_columns(
    include_prop_lines: bool = False,
    *,
    include_prop_prices: bool = False,
) -> tuple[str, ...]:
    """Return the Parquet columns for this export.

    The default is :data:`OUTPUT_COLUMNS`. ``include_prop_lines`` appends
    ``prop_line_<market>`` after the labels. ``include_prop_prices`` appends
    the two American prices after those lines, then one JSON quote list per
    market. Neither flag reorders the default columns. Prices require lines.

    Raises:
        DatasetError: prices are requested while lines are off.
    """
    if include_prop_prices and not include_prop_lines:
        raise DatasetError(
            "include_prop_prices requires include_prop_lines. "
            "The default export does not change columns."
        )
    if not include_prop_lines:
        return OUTPUT_COLUMNS
    columns = OUTPUT_COLUMNS + prop_line_column_names()
    if include_prop_prices:
        columns = columns + prop_price_column_names() + prop_book_quotes_column_names()
    return columns


class DatasetError(ValueError):
    """The loaded rows cannot be turned into a dataset."""


@dataclass(frozen=True, slots=True)
class Dataset:
    """Output rows and the metadata dict written beside the Parquet."""

    rows: list[dict[str, object]]
    metadata: dict[str, object]


def parse_seasons(text: str) -> tuple[int, int]:
    """Parse ``START:END``. Both years are inclusive.

    Raises:
        argparse.ArgumentTypeError: the text is not two four-digit years,
            or the end is before the start.
    """
    parts = text.strip().split(":")
    if len(parts) != 2 or not all(len(part) == 4 and part.isdigit() for part in parts):
        raise argparse.ArgumentTypeError(
            "seasons must be START:END with four-digit years; both ends are inclusive"
        )
    start, end = int(parts[0]), int(parts[1])
    if end < start:
        raise argparse.ArgumentTypeError("season end is before start; both ends are inclusive")
    return start, end


# Inclusive BDL start years for the SPO-168 export.
# 2020 is the 2020-21 season. 2025 is the 2025-26 season.
MULTISEASON_LINE_FREE_START = 2020
MULTISEASON_LINE_FREE_END = 2025


def assert_multiseason_line_free_span(season_start: int, season_end: int) -> tuple[int, int]:
    """Return the span when it is the 2020-21 through 2025-26 export.

    2026-27 is BDL season 2026. Games from October 2026 on carry that year.
    This function rejects that year. It also rejects any other span, including
    the wider export ``2015:2025``. ``export_dataset`` does not call this
    function. The multi-season trainer does, before a fold is built.

    Args:
        season_start: First output season, inclusive.
        season_end: Last output season, inclusive.

    Returns:
        ``(2020, 2025)`` when that is the request.

    Raises:
        DatasetError: the span is not ``2020:2025``, or either end is 2026
            or later.
    """
    if season_start >= EXCLUDED_SEASON or season_end >= EXCLUDED_SEASON:
        raise DatasetError(
            "2026-27 is not read. "
            f"Requested {season_start}:{season_end}."
        )
    if (
        season_start != MULTISEASON_LINE_FREE_START
        or season_end != MULTISEASON_LINE_FREE_END
    ):
        raise DatasetError(
            "the line-free multi-season export reads "
            f"{MULTISEASON_LINE_FREE_START}:{MULTISEASON_LINE_FREE_END} only. "
            f"Requested {season_start}:{season_end}."
        )
    return season_start, season_end


def _iso_date(text: str) -> date:
    """Parse ``YYYY-MM-DD`` for ``--placeholder-era-before``."""
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "placeholder-era-before must be YYYY-MM-DD"
        ) from exc


def _hours(text: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("hours-before-tip must be a number") from exc
    if value < 0 or value != value or value == float("inf"):
        raise argparse.ArgumentTypeError("hours-before-tip must be a finite number >= 0")
    return value


def build_parser() -> argparse.ArgumentParser:
    """Return the CLI parser. ``--hours-before-tip`` defaults to 3."""
    parser = argparse.ArgumentParser(
        prog="python -m app.ml.build_dataset",
        description=(
            "Export one Parquet row per player_game_stats row. "
            "Season endpoints are inclusive. "
            "Opening game odds are the median across books visible at T."
        ),
    )
    parser.add_argument(
        "--dsn-env",
        required=True,
        help="Environment variable that holds the read-only DSN. The value is never printed.",
    )
    parser.add_argument(
        "--seasons",
        required=True,
        type=parse_seasons,
        help="Inclusive season range START:END, for example 2015:2025.",
    )
    parser.add_argument(
        "--hours-before-tip",
        type=_hours,
        default=DEFAULT_HOURS_BEFORE_TIP,
        help="Hours before tip-off that define T. Default: 3.",
    )
    parser.add_argument(
        "--out",
        required=True,
        type=Path,
        help="Parquet path. Metadata is written to <file>.meta.json.",
    )
    parser.add_argument("--league", default="nba", choices=("nba",))
    parser.add_argument(
        "--absence-source",
        choices=(SOURCE_REPORTED, SOURCE_ACTUAL),
        default=SOURCE_REPORTED,
        help=(
            "Absence numbers to store. reported (default) is the pregame export. "
            "actual is the box-score stand-in export: info_source is standin and "
            "the official count columns stay empty. Output column names do not change."
        ),
    )
    parser.add_argument(
        "--admit-placeholder-openers",
        action="store_true",
        help=(
            "Also treat an opening game-odds row stamped exactly at tip as pregame, "
            "when the game date is strictly before --placeholder-era-before. "
            "Default: off. Prop odds are never included. "
            "Off matches the strict snapshot_at <= T rule."
        ),
    )
    parser.add_argument(
        "--placeholder-era-before",
        type=_iso_date,
        default=None,
        help=(
            "Game dates strictly before this day are the placeholder era. "
            "Used only with --admit-placeholder-openers. "
            "Omitted means 2026-01-01, which is not measured in "
            "docs/decisions/SPO-138/data-model.md or the SPO-138k task summary. "
            "Confirm that date on real data."
        ),
    )
    parser.add_argument(
        "--include-prop-lines",
        action="store_true",
        help=(
            "Add prop_line_<market> columns. Default: off, and the column list "
            "does not change. A snapshot counts when snapshot_at <= T, the same "
            "rule as game odds. Exactly T is in. A later snapshot is out. "
            "--admit-placeholder-openers does not admit prop rows."
        ),
    )
    parser.add_argument(
        "--include-prop-prices",
        action="store_true",
        help=(
            "With --include-prop-lines, add prop_over_odds_<market> and "
            "prop_under_odds_<market>. Default: off, and the column list "
            "does not change. Prices use snapshot_at <= T, the same rule "
            "as the line. Exactly T is in. A later snapshot is out."
        ),
    )
    parser.add_argument(
        "--exclude-props-at-T",
        action="store_true",
        dest="exclude_props_at_t",
        help=(
            "With --include-prop-lines, drop a prop snapshot stamped exactly "
            "at T. Default: off, so exactly T stays in. A snapshot after T "
            "is out either way. This does not admit tip-stamped props."
        ),
    )
    return parser


def metadata_path(parquet_path: Path) -> Path:
    """Return ``<file>.meta.json`` for ``--out <file>.parquet``."""
    path = Path(parquet_path)
    if path.suffix == ".parquet":
        return path.with_suffix(".meta.json")
    return path.with_name(path.name + ".meta.json")


def read_git_head() -> str:
    """Return the current commit, or ``unknown`` when git cannot answer."""
    try:
        output = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=_REPO_ROOT,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
    except (subprocess.SubprocessError, OSError):
        return "unknown"
    sha = output.strip()
    if len(sha) != 40 or any(ch not in "0123456789abcdef" for ch in sha):
        return "unknown"
    return sha


def _json_number(value: float) -> int | float:
    if value == int(value):
        return int(value)
    return value


def _index_games(games: Sequence[GameRecord], league: str) -> dict[tuple[str, int], GameRecord]:
    indexed: dict[tuple[str, int], GameRecord] = {}
    for game in games:
        if game.league != league:
            continue
        key = (game.league, game.bdl_game_id)
        if key in indexed:
            raise DatasetError(f"duplicate game {game.bdl_game_id}")
        indexed[key] = game
    return indexed


def _group_stats(stats: Sequence[StatRecord], league: str) -> dict[tuple[str, int], list[StatRecord]]:
    grouped: dict[tuple[str, int], list[StatRecord]] = {}
    seen: set[tuple[str, int, int]] = set()
    for row in stats:
        if row.league != league:
            continue
        key = (row.league, row.bdl_game_id, row.bdl_player_id)
        if key in seen:
            raise DatasetError(
                f"duplicate player_game_stats row for game {row.bdl_game_id} "
                f"player {row.bdl_player_id}"
            )
        seen.add(key)
        grouped.setdefault((row.league, row.bdl_player_id), []).append(row)
    return grouped


def _group_odds(
    odds: Sequence[GameOddsRecord], league: str
) -> dict[tuple[str, int], list[GameOddsRecord]]:
    grouped: dict[tuple[str, int], list[GameOddsRecord]] = {}
    for row in odds:
        if row.league != league:
            continue
        grouped.setdefault((row.league, row.bdl_game_id), []).append(row)
    return grouped


def _odds_coverage(rows: Sequence[Mapping[str, object]]) -> dict[str, int]:
    """Coverage of the opening-odds features on kept player-game rows.

    Counts are rows, not books. Two players in one game stay two rows, and
    a game is counted once in ``games_with_eligible_book``.
    """
    games: set[int] = set()
    with_spread = 0
    with_total = 0
    with_implied = 0
    without_books = 0
    for row in rows:
        books = row["opening_books"]
        if books == 0:
            without_books += 1
        elif isinstance(books, int):
            game_id = row["bdl_game_id"]
            if isinstance(game_id, int):
                games.add(game_id)
        if row["opening_spread_home"] is not None:
            with_spread += 1
        if row["opening_total"] is not None:
            with_total += 1
        if row["team_implied_points"] is not None:
            with_implied += 1
    return {
        "kept_rows": len(rows),
        "rows_with_spread_median": with_spread,
        "rows_with_total_median": with_total,
        "rows_with_implied_points": with_implied,
        "rows_with_no_eligible_book": without_books,
        "games_with_eligible_book": len(games),
    }


def _index_actuals(
    actuals: Sequence[ActualRecord], league: str
) -> dict[tuple[str, int, int], dict[str, int | None]]:
    indexed: dict[tuple[str, int, int], dict[str, int | None]] = {}
    for actual in actuals:
        if actual.league != league:
            continue
        key = (actual.league, actual.bdl_game_id, actual.bdl_player_id)
        bucket = indexed.setdefault(key, {})
        current = bucket.get(actual.market)
        if actual.market in bucket and current != actual.actual_value:
            raise DatasetError(f"conflicting label for {actual.market}")
        bucket[actual.market] = actual.actual_value
    return indexed


@dataclass(frozen=True, slots=True)
class _AbsenceCell:
    """Absence columns for one player-game, plus how the row was sourced."""

    info_source: str
    used_actual: bool
    used_lineup: bool
    values: dict[str, object]


class _AbsenceReader:
    """Calls ``team_absences`` once per team-game and caches the result."""

    def __init__(
        self,
        stats: Sequence[StatRecord],
        injuries: Sequence[InjuryRecord],
        lineups: Sequence[LineupRecord],
        projected: Sequence[ProjectedStarterRow],
        *,
        league: str,
        source: str,
        coverage: str,
        official_rows: Sequence[OfficialReportRow] | None = None,
        official_refreshes: Sequence[OfficialRefresh] = (),
    ) -> None:
        self.league = league
        self.source = source
        self.coverage = coverage
        self.injuries = injuries
        self.lineups = lineups
        self.projected = projected
        self.official_rows = official_rows
        self.official_refreshes = tuple(official_refreshes)
        self.index = AbsenceIndex(stats) if league == NBA else None
        self.cache: dict[tuple[int, int], TeamAbsences] = {}
        self._official_teams: dict[tuple[int, int, datetime], OfficialTeamRead] = {}
        self.unknown_status_count = 0

    def _for_team(
        self,
        team_id: int,
        game_id: int,
        target_date: date,
        as_of: datetime,
    ) -> TeamAbsences:
        key = (game_id, team_id)
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        if self.index is None:
            raise DatasetError("absence index is missing")
        bundle = self.index.bundle(self.league, team_id, target_date, game_id)
        result = team_absences(
            self.league,
            team_id,
            game_id,
            as_of,
            self.source,
            target_date=target_date,
            stats=bundle,
            injuries=self.injuries,
        )
        self.cache[key] = result
        self.unknown_status_count += result.unknown_status_count
        return result

    def _official_team(
        self,
        team_id: int,
        game_id: int,
        target_date: date,
        as_of: datetime,
    ) -> OfficialTeamRead:
        key = (game_id, team_id, as_of)
        cached = self._official_teams.get(key)
        if cached is not None:
            return cached
        if self.index is None or self.official_rows is None:
            raise DatasetError("official injury rows are missing")
        read = read_official_team(
            self.official_rows,
            self.official_refreshes,
            league=self.league,
            team=team_id,
            game=game_id,
            as_of=as_of,
            target_date=target_date,
            stats=self.index.bundle(self.league, team_id, target_date, game_id),
        )
        if read.result is not None:
            self.unknown_status_count += read.result.unknown_status_count
        self._official_teams[key] = read
        return read

    def _official_columns(
        self,
        target: StatRecord,
        as_of: datetime,
        opp_id: int | None,
    ) -> dict[str, object]:
        if self.index is None or self.official_rows is None:
            raise DatasetError("official injury rows are missing")
        team_read = self._official_team(
            target.bdl_team_id, target.bdl_game_id, target.game_date, as_of
        )
        opp_read = None
        bundles = self.index.bundle(
            self.league, target.bdl_team_id, target.game_date, target.bdl_game_id
        )
        if opp_id is not None:
            opp_read = self._official_team(opp_id, target.bdl_game_id, target.game_date, as_of)
            bundles = bundles + self.index.bundle(
                self.league, opp_id, target.game_date, target.bdl_game_id
            )
        own_status = None
        if team_read.kind == TEAM_READY:
            own_status = official_player_status(
                self.official_rows,
                self.league,
                target.bdl_game_id,
                target.bdl_team_id,
                target.bdl_player_id,
                as_of,
            )
        return official_columns_for_player(
            team_read,
            opp_read,
            stats=bundles,
            league=self.league,
            team=target.bdl_team_id,
            opponent=opp_id,
            target_date=target.game_date,
            player_id=target.bdl_player_id,
            own_status=own_status,
        )

    def cell(self, target: StatRecord, game: GameRecord, as_of: datetime) -> _AbsenceCell:
        """Build absence columns for one row. T is ``as_of`` and is not rebuilt."""
        if self.league != NBA or self.index is None:
            values: dict[str, object] = dict(null_absence_features())
            values["is_starter"] = None
            values["player_injury_status"] = None
            values.update(blank_official_counts())
            return _AbsenceCell(INFO_PREGAME, False, False, values)
        starter = starter_for_player(
            league=target.league,
            game=target.bdl_game_id,
            team=target.bdl_team_id,
            player_id=target.bdl_player_id,
            season=target.season,
            as_of=as_of,
            lineups=self.lineups,
            projected=self.projected,
        )
        used_actual = self.source == SOURCE_ACTUAL
        used_lineup = starter.source == STARTER_GAME_LINEUPS
        info = INFO_STANDIN if used_actual or used_lineup else INFO_PREGAME
        if self.official_rows is not None and self.source == SOURCE_REPORTED:
            opp_id = opponent_team(game.home_team_id, game.visitor_team_id, target.bdl_team_id)
            columns = self._official_columns(target, as_of, opp_id)
            if info == INFO_STANDIN:
                columns["player_injury_status"] = None
            columns["is_starter"] = starter.is_starter
            return _AbsenceCell(info, False, used_lineup, columns)
        team_result = self._for_team(
            target.bdl_team_id, target.bdl_game_id, target.game_date, as_of
        )
        opp_id = opponent_team(game.home_team_id, game.visitor_team_id, target.bdl_team_id)
        feature_stats: tuple[StatRecord, ...] = self.index.bundle(
            self.league, target.bdl_team_id, target.game_date, target.bdl_game_id
        )
        opp_result = None
        if opp_id is not None:
            opp_result = self._for_team(opp_id, target.bdl_game_id, target.game_date, as_of)
            feature_stats = feature_stats + self.index.bundle(
                self.league, opp_id, target.game_date, target.bdl_game_id
            )
        columns: dict[str, object] = dict(
            absence_feature_values(
                team_result=team_result,
                opponent_result=opp_result,
                stats=feature_stats,
                league=self.league,
                team=target.bdl_team_id,
                opponent=opp_id,
                target_date=target.game_date,
                player_id=target.bdl_player_id,
                known=absence_features_known(source=self.source, coverage=self.coverage),
            )
        )
        columns["is_starter"] = starter.is_starter
        if info == INFO_STANDIN:
            columns["player_injury_status"] = None
        else:
            columns["player_injury_status"] = own_injury_status(
                self.injuries, target.league, target.bdl_player_id, as_of
            )
        columns.update(blank_official_counts())
        return _AbsenceCell(info, used_actual, used_lineup, columns)


def absence_coverage_note(
    absence_source: str,
    injury_coverage: str,
    relation_note: str | None = None,
) -> str:
    """Sentence stored as ``absence_coverage_note`` in ``<file>.meta.json``.

    ``reported`` returns the existing coverage sentence, so a default export
    matches the previous note. ``actual`` fills the minute and share columns
    from the box score, so the sentence must not say those features stay empty.
    """
    if absence_source != SOURCE_ACTUAL:
        return coverage_note(injury_coverage, relation_note)
    if injury_coverage == COVERAGE_COVERED:
        coverage = "Injury coverage was marked covered."
    elif relation_note and "present" in relation_note:
        coverage = (
            "source_covered is present but this export does not read its columns, "
            "so official-report coverage stays unknown."
        )
    else:
        coverage = (
            "source_covered is not in the schema. An empty injury list is unknown, not healthy."
        )
    return (
        f"{coverage} absence_source is actual. Minute and share columns are the "
        "box-score stand-in (info_source standin) and are filled from who did not "
        "play. Official count columns stay empty. These are not pregame features."
    )


def assemble_dataset(
    games: Sequence[GameRecord],
    stats: Sequence[StatRecord],
    actuals: Sequence[ActualRecord],
    *,
    season_start: int,
    season_end: int,
    hours_before_tip: float = DEFAULT_HOURS_BEFORE_TIP,
    git_head: str,
    league: str = "nba",
    odds: Sequence[GameOddsRecord] = (),
    injuries: Sequence[InjuryRecord] = (),
    lineups: Sequence[LineupRecord] = (),
    projected: Sequence[ProjectedStarterRow] = (),
    absence_source: str = SOURCE_REPORTED,
    injury_coverage: str = COVERAGE_UNKNOWN,
    coverage_relation_note: str | None = None,
    official_rows: Sequence[OfficialReportRow] | None = None,
    official_refreshes: Sequence[OfficialRefresh] = (),
    admit_placeholder_openers: bool = False,
    placeholder_era_before: date | None = None,
    placeholder_era_source: str = "documented_default",
    include_prop_lines: bool = False,
    prop_snapshots: Sequence[PropSnapshot] = (),
    exclude_props_at_t: bool = False,
    include_prop_prices: bool = False,
) -> Dataset:
    """Build dataset rows from already loaded records.

    Stats from seasons before ``season_start`` are features only. They are
    not dropped when the output window starts. A row whose labels are all
    NULL is removed. ``info_source`` is ``pregame`` unless the row used
    box-score absence or ``game_lineups.starter``.

    Absence features use the same T as the odds features. When
    ``injury_coverage`` is unknown and ``absence_source`` is ``reported``,
    those features are NULL rather than zero.

    Args:
        games: Schedule rows, including the season before the output window.
        stats: Player-game rows for that same load window.
        actuals: Label rows for the output seasons.
        odds: Opening game-odds rows for the load window. Empty means every
            odds feature is NULL and every odds count is 0. Rows that are
            not opening, have no timestamp, or are after T do not count.
        injuries: Injury snapshots. The reported read keeps ``snapshot_at <= T``.
        lineups: Actual ``game_lineups`` rows. Using ``starter`` on a
            2025-26-or-later game marks the row ``standin``.
        projected: Projected starters. The newest ``updated_at`` with
            ``first_seen_at <= T`` is the pregame starter flag.
        absence_source: ``reported`` or ``actual``. ``actual`` is the
            box-score stand-in and marks every NBA row ``standin``.
        injury_coverage: ``unknown`` or ``covered``. Unknown does not emit
            pregame zeros on the snapshot path.
        coverage_relation_note: Optional sentence from the schema check.
        official_rows: Official report lines. None keeps the snapshot path.
            A list, including an empty one, turns the official path on for
            ``source='reported'``. Box-score ``source='actual'`` does not
            read these rows and does not fill the official count columns.
        official_refreshes: Complete ``injuries_nba_official`` refreshes.
            Numbers are stored only when one of them covers that row's T.
        season_start: First output season, inclusive.
        season_end: Last output season, inclusive.
        hours_before_tip: Subtracted from tip-off. Defaults to 3.
        git_head: Commit recorded in the metadata.
        league: League to keep. Ids overlap across leagues, so the other
            league is ignored. Absence logic runs for NBA only.
        admit_placeholder_openers: Default false. True also keeps opening
            game-odds rows stamped exactly at the game's real tip when the
            game date is before ``placeholder_era_before``. T itself does
            not move. Prop odds are not read.
        placeholder_era_before: Era cutoff. None uses 2026-01-01 and records
            that default as unconfirmed.
        placeholder_era_source: ``documented_default``, ``cli``, or ``caller``.
            Stored in metadata. It does not change which rows match.
        include_prop_lines: Default false. False does not read
            ``prop_snapshots`` and does not add columns. True adds
            ``prop_line_<market>`` from snapshots at or before T.
            ``admit_placeholder_openers`` is not applied to those snapshots.
        prop_snapshots: Prop rows. Ignored when ``include_prop_lines`` is
            false, including when the list is non-empty.
        exclude_props_at_t: Default false. True drops snapshots whose
            instant equals T. Requires ``include_prop_lines``.
        include_prop_prices: Default false. True adds the American over
            and under prices from the same ``snapshot_at <= T`` books as
            the line. Requires ``include_prop_lines``. Off leaves the
            default columns unchanged.

    Returns:
        Kept rows and the metadata dict.
    """
    if season_end < season_start:
        raise DatasetError("season end is before season start")
    if absence_source not in (SOURCE_ACTUAL, SOURCE_REPORTED):
        raise DatasetError("absence source must be actual or reported")
    if injury_coverage not in (COVERAGE_UNKNOWN, COVERAGE_COVERED):
        raise DatasetError("injury coverage must be unknown or covered")
    if placeholder_era_source not in ("documented_default", "cli", "caller"):
        raise DatasetError("placeholder era source must be documented_default, cli, or caller")
    if exclude_props_at_t and not include_prop_lines:
        raise DatasetError(
            "exclude_props_at_t requires include_prop_lines. "
            "The default export does not read prop snapshots."
        )
    if include_prop_prices and not include_prop_lines:
        raise DatasetError(
            "include_prop_prices requires include_prop_lines. "
            "The default export does not change columns."
        )
    era_before = (
        DEFAULT_PLACEHOLDER_ERA_BEFORE
        if placeholder_era_before is None
        else placeholder_era_before
    )
    by_game = _index_games(games, league)
    by_player = _group_stats(stats, league)
    by_label = _index_actuals(actuals, league)
    by_odds = _group_odds(odds, league)
    by_prop = _group_props(prop_snapshots) if include_prop_lines else {}
    active_columns = output_columns(
        include_prop_lines,
        include_prop_prices=include_prop_prices,
    )
    active_set = set(active_columns)
    reader = _AbsenceReader(
        stats,
        injuries,
        lineups,
        projected,
        league=league,
        source=absence_source,
        coverage=injury_coverage,
        official_rows=official_rows,
        official_refreshes=official_refreshes,
    )

    kept: list[dict[str, object]] = []
    flags: dict[tuple[int, int], tuple[bool, bool]] = {}
    candidates = 0
    fallbacks = 0
    for player_rows in by_player.values():
        for target in player_rows:
            if target.season < season_start or target.season > season_end:
                continue
            candidates += 1
            game = by_game.get((target.league, target.bdl_game_id))
            if game is None:
                raise DatasetError(f"game {target.bdl_game_id} is missing from the loaded games")
            if game.game_date != target.game_date or game.season != target.season:
                raise DatasetError(
                    f"game {target.bdl_game_id} does not match the stat row's date or season"
                )
            instant = prediction_instant(game.game_date, game.datetime_utc, hours_before_tip)
            row = features_for_target(player_rows, target, game)
            row["as_of"] = instant.as_of
            row["tip_fallback"] = instant.tip_fallback
            home_flag = row["is_home"]
            if home_flag is not None and not isinstance(home_flag, bool):
                raise DatasetError("is_home must be a bool or null")
            row.update(
                opening_odds_features(
                    by_odds.get((target.league, target.bdl_game_id), ()),
                    league=target.league,
                    bdl_game_id=target.bdl_game_id,
                    is_home=home_flag if isinstance(home_flag, bool) else None,
                    as_of=instant.as_of,
                    admit_placeholder_openers=admit_placeholder_openers,
                    tip=game.datetime_utc,
                    game_date=game.game_date,
                    placeholder_era_before=era_before,
                )
            )
            cell = reader.cell(target, game, instant.as_of)
            row["info_source"] = cell.info_source
            row.update(cell.values)
            labels = pivot_labels(by_label.get((target.league, target.bdl_game_id, target.bdl_player_id), {}))
            if labels is None:
                continue
            row.update(labels)
            if include_prop_lines:
                prop_rows = by_prop.get((target.league, target.bdl_game_id, target.bdl_player_id), ())
                row.update(
                    prop_line_feature_values(
                        prop_rows,
                        league=target.league,
                        bdl_game_id=target.bdl_game_id,
                        bdl_player_id=target.bdl_player_id,
                        as_of=instant.as_of,
                        exclude_exact_t=exclude_props_at_t,
                    )
                )
                if include_prop_prices:
                    row.update(
                        prop_price_feature_values(
                            prop_rows,
                            league=target.league,
                            bdl_game_id=target.bdl_game_id,
                            bdl_player_id=target.bdl_player_id,
                            as_of=instant.as_of,
                            exclude_exact_t=exclude_props_at_t,
                        )
                    )
                    row.update(
                        prop_book_quote_values(
                            prop_rows,
                            league=target.league,
                            bdl_game_id=target.bdl_game_id,
                            bdl_player_id=target.bdl_player_id,
                            as_of=instant.as_of,
                            exclude_exact_t=exclude_props_at_t,
                        )
                    )
            extra = [name for name in row if name not in active_set]
            missing = [name for name in active_columns if name not in row]
            if extra or missing:
                raise DatasetError(f"row columns missing={missing} extra={extra}")
            kept.append(row)
            flags[(target.bdl_game_id, target.bdl_player_id)] = (cell.used_actual, cell.used_lineup)
            if instant.tip_fallback:
                fallbacks += 1

    kept.sort(key=lambda item: (item["date"], item["bdl_game_id"], item["bdl_player_id"]))
    null_counts = {column: 0 for column in label_column_names()}
    actual_rows = 0
    lineup_rows = 0
    for row in kept:
        for column in null_counts:
            if row[column] is None:
                null_counts[column] += 1
        game_id = row["bdl_game_id"]
        player_id = row["bdl_player_id"]
        if isinstance(game_id, int) and isinstance(player_id, int):
            used_actual, used_lineup = flags[(game_id, player_id)]
            actual_rows += int(used_actual)
            lineup_rows += int(used_lineup)
    pregame_rows = rows_for_final_scores(kept)
    if len(pregame_rows) == len(kept):
        info_meta = INFO_PREGAME
    elif not pregame_rows:
        info_meta = INFO_STANDIN
    else:
        info_meta = "mixed"
    metadata: dict[str, object] = {
        "seasons": {"start": season_start, "end": season_end, "inclusive": True},
        "history_season_start": season_start - 1,
        "hours_before_tip": _json_number(hours_before_tip),
        "t_rule": T_RULE,
        "null_tip_fallback_count": fallbacks,
        "git_head": git_head,
        "row_count": len(kept),
        "rows_before_label_filter": candidates,
        "label_drop_count": candidates - len(kept),
        "label_null_counts": null_counts,
        "info_source": info_meta,
        "info_source_counts": {
            INFO_PREGAME: len(pregame_rows),
            INFO_STANDIN: len(kept) - len(pregame_rows),
        },
        "pregame_row_count": len(pregame_rows),
        "standin_row_count": len(kept) - len(pregame_rows),
        "standin_actual_row_count": actual_rows,
        "standin_lineup_row_count": lineup_rows,
        "league": league,
        "feature_sources": list(feature_source_names()),
        "absence_sources": list(absence_source_names()),
        "absence_features": (
            list(ABSENCE_FEATURE_COLUMNS)
            + ["is_starter", "player_injury_status"]
            + list(OFFICIAL_COUNT_COLUMNS)
        ),
        "absence_coverage": injury_coverage,
        "absence_coverage_note": absence_coverage_note(
            absence_source, injury_coverage, coverage_relation_note
        ),
        "unknown_injury_status_count": reader.unknown_status_count,
        "label_source": "prop_actuals",
        "game_odds_features": list(ODDS_COLUMNS),
        "game_odds_coverage": _odds_coverage(kept),
        "game_odds_measurement": MEASUREMENT_STATUS,
        "game_odds_measurement_sql": MEASUREMENT_SQL,
        "game_odds_limitation": OPENING_ODDS_LIMITATION,
        "placeholder_openers": placeholder_metadata(
            admit=admit_placeholder_openers,
            era_before=era_before,
            era_source=placeholder_era_source,
        ),
        "include_prop_lines": include_prop_lines,
        "include_prop_prices": include_prop_prices,
        "exclude_props_at_t": exclude_props_at_t,
        "prop_price_features": list(prop_price_column_names()) if include_prop_prices else [],
        "prop_line_features": list(prop_line_column_names()) if include_prop_lines else [],
        "prop_line_rule": PROP_LINE_RULE,
        "prop_line_non_null_rows": _prop_line_non_null_rows(kept) if include_prop_lines else 0,
    }
    return Dataset(rows=kept, metadata=metadata)


def _group_props(
    snapshots: Sequence[PropSnapshot],
) -> dict[tuple[str, int, int], list[PropSnapshot]]:
    grouped: dict[tuple[str, int, int], list[PropSnapshot]] = {}
    for row in snapshots:
        key = (row.league, row.bdl_game_id, row.bdl_player_id)
        grouped.setdefault(key, []).append(row)
    return grouped


def _prop_line_non_null_rows(rows: Sequence[Mapping[str, object]]) -> int:
    names = prop_line_column_names()
    count = 0
    for row in rows:
        if any(row.get(name) is not None for name in names):
            count += 1
    return count


def frame_from_rows(rows: Sequence[Mapping[str, object]]) -> object:
    """Build a DataFrame with nullable integers and floats.

    The return type is the pandas DataFrame. Pandas is imported here so
    importing the assembler does not import it, and the API process never
    reaches this function.
    """
    import pandas as pd

    price_name = prop_over_odds_column("player_points")
    include_prop_prices = bool(rows) and price_name in rows[0]
    include_prop_lines = bool(rows) and (
        prop_line_column_names()[0] in rows[0] or include_prop_prices
    )
    columns = output_columns(include_prop_lines, include_prop_prices=include_prop_prices)
    frame = pd.DataFrame(list(rows), columns=list(columns))
    for name in INT_COLUMNS:
        frame[name] = pd.to_numeric(frame[name], errors="coerce").astype("Int64")
    float_columns = FLOAT_COLUMNS + (prop_line_column_names() if include_prop_lines else ())
    if include_prop_prices:
        float_columns = float_columns + prop_price_column_names()
    for name in float_columns:
        frame[name] = pd.to_numeric(frame[name], errors="coerce").astype("Float64")
    for name in NULLABLE_BOOL_COLUMNS:
        frame[name] = frame[name].astype("boolean")
    frame["tip_fallback"] = frame["tip_fallback"].astype("boolean")
    frame["player_injury_status"] = frame["player_injury_status"].astype("string")
    frame["as_of"] = pd.to_datetime(frame["as_of"], utc=True)
    frame["date"] = pd.to_datetime(frame["date"]).dt.date
    return frame


def write_outputs(dataset: Dataset, out: Path) -> Path:
    """Write the Parquet file and ``<file>.meta.json``. Return the meta path."""
    import pandas as pd

    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    frame = frame_from_rows(dataset.rows)
    if not isinstance(frame, pd.DataFrame):
        raise DatasetError("internal frame was not a DataFrame")
    frame.to_parquet(path, index=False, engine="pyarrow")
    meta_path = metadata_path(path)
    meta_path.write_text(
        json.dumps(dataset.metadata, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return meta_path


async def export_dataset(
    *,
    dsn_env: str,
    season_start: int,
    season_end: int,
    hours_before_tip: float,
    out: Path,
    league: str = "nba",
    git_head: str | None = None,
    absence_source: str = SOURCE_REPORTED,
    admit_placeholder_openers: bool = False,
    placeholder_era_before: date | None = None,
    placeholder_era_source: str = "documented_default",
    include_prop_lines: bool = False,
    exclude_props_at_t: bool = False,
    include_prop_prices: bool = False,
) -> dict[str, object]:
    """Load one window and write Parquet plus metadata.

    The connection is read-only and is closed before the files are written.
    ``absence_source`` defaults to ``reported``. ``actual`` is the box-score
    stand-in export. It does not change the output column names.
    ``include_prop_lines`` defaults to false and does not query prop snapshots.
    ``exclude_props_at_t`` defaults to false and only applies when prop lines
    are included. ``include_prop_prices`` defaults to false, requires lines,
    and adds the posted over and under prices from the same clock.
    """
    from app.ml.prop_lines import load_prop_line_snapshots

    if include_prop_prices and not include_prop_lines:
        raise DatasetError(
            "include_prop_prices requires include_prop_lines. "
            "The default export does not change columns."
        )
    dsn = dsn_from_env(dsn_env)
    conn = await connect_readonly(dsn)
    try:
        loaded_seasons = load_span(season_start, season_end)
        games, stats = await load_feature_rows(conn, league=league, seasons=loaded_seasons)
        odds = await load_opening_game_odds(conn, league=league, seasons=loaded_seasons)
        actuals = await load_labels(
            conn, league=league, seasons=output_span(season_start, season_end)
        )
        prop_snapshots: tuple[PropSnapshot, ...] = ()
        if include_prop_lines:
            prop_snapshots = tuple(
                await load_prop_line_snapshots(
                    conn,
                    league=league,
                    seasons=loaded_seasons,
                    include_prop_lines=True,
                    include_prop_prices=include_prop_prices,
                )
            )
        coverage, relation_note = await injury_coverage_status(conn)
        injuries = await load_injuries(conn, league=league)
        lineups = await load_lineups(conn, league=league, seasons=loaded_seasons)
        projected = await load_projected_starters(conn, league=league, seasons=loaded_seasons)
        official = await load_official_injury_inputs(conn, league=league)
    finally:
        await conn.close()
    official_rows = None if official is None else official[0]
    official_refreshes = () if official is None else official[1]
    dataset = assemble_dataset(
        games,
        stats,
        actuals,
        season_start=season_start,
        season_end=season_end,
        hours_before_tip=hours_before_tip,
        git_head=git_head if git_head is not None else read_git_head(),
        league=league,
        odds=odds,
        injuries=injuries,
        lineups=lineups,
        projected=projected,
        injury_coverage=coverage,
        coverage_relation_note=relation_note,
        official_rows=official_rows,
        official_refreshes=official_refreshes,
        absence_source=absence_source,
        admit_placeholder_openers=admit_placeholder_openers,
        placeholder_era_before=placeholder_era_before,
        placeholder_era_source=placeholder_era_source,
        include_prop_lines=include_prop_lines,
        prop_snapshots=prop_snapshots,
        exclude_props_at_t=exclude_props_at_t,
        include_prop_prices=include_prop_prices,
    )
    write_outputs(dataset, out)
    logger.info("wrote %s rows", dataset.metadata["row_count"])
    return dataset.metadata


def main(argv: list[str] | None = None) -> int:
    """CLI entry. Returns 0 on success and 1 on a data or connection error."""
    args = build_parser().parse_args(argv)
    start, end = args.seasons
    try:
        meta = asyncio.run(
            export_dataset(
                dsn_env=args.dsn_env,
                season_start=start,
                season_end=end,
                hours_before_tip=args.hours_before_tip,
                out=args.out,
                league=args.league,
                absence_source=args.absence_source,
                admit_placeholder_openers=args.admit_placeholder_openers,
                placeholder_era_before=args.placeholder_era_before,
                placeholder_era_source=(
                    "documented_default" if args.placeholder_era_before is None else "cli"
                ),
                include_prop_lines=args.include_prop_lines,
                exclude_props_at_t=args.exclude_props_at_t,
                include_prop_prices=args.include_prop_prices,
            )
        )
    except (LoadError, DatasetError, OSError, ValueError) as exc:
        print(sanitize_error(exc), file=sys.stderr)
        return 1
    print(f"wrote {meta['row_count']} rows to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
