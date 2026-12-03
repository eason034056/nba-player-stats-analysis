"""Line-free multi-season split for 2020-21 through 2025-26.

The betting line is not a training column. Features are box-score form
and injury columns. The target is the actual stat. A prop line may sit
on a prediction record so a later scorer can subtract it from the
prediction. It is not copied into the matrix.

Train is 2020-21 through 2023-24. 2024-25 is the validation season, for
hyperparameters and the pick margin only. 2025-26 is the test season and
is scored once. 2026-27 raises. This module does not open a database and
does not search hyperparameters.

The fit uses :func:`app.ml.ablation_injury.fit_arm` and the locked
histogram gradient boosting family. The line is not a training column.
:func:`attach_pick_scores` calls :func:`app.ml.edge_picks.evaluate_edge_picks`
after the fit. That scorer uses ``edge = prediction - line`` only.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime

import numpy as np
import pandas as pd

from app.ml.ablation_injury import (
    fit_arm,
    numeric_matrix,
    official_coverage_count,
)
from app.ml.asof import T_RULE
from app.ml.baseline import (
    BINARY_MARKETS,
    EXCLUDED_SEASON,
    HEADLINE_INFO_SOURCE,
    HEADLINE_SEASON_TYPE,
    NAIVE_COMPONENTS,
    SUM_MARKETS,
    naive_projection,
)
from app.ml.build_dataset import (
    MULTISEASON_LINE_FREE_END,
    MULTISEASON_LINE_FREE_START,
)
from app.ml.edge_picks import DEFAULT_SEED, evaluate_edge_picks
from app.ml.edge_vs_line import margin_hit_grid_edge
from app.ml.line_free import (
    assert_line_free_features,
    is_denied_feature,
    line_free_feature_names as _shared_line_free_feature_names,
)
from app.ml.prop_lines import prices_at_posted_line, prop_book_quotes_column
from app.ml.train_baseline import (
    FittedBaseline,
    _predict_probability,
    _predict_regression,
    _stored_code_version,
    _take_columns,
    mask_command_string,
)

# 2020-21 .. 2023-24 train. 2024-25 validates. 2025-26 is the one test.
TRAIN_SEASONS: tuple[int, ...] = (2020, 2021, 2022, 2023)
VALIDATION_SEASON = 2024
TEST_SEASON = 2025
# Fit seed for this study. Pick intervals use edge_picks.DEFAULT_SEED (164)
# so the bootstrap matches the edge study.
SEED = 168

# Inclusive regular-season dates from the NBA.com schedule releases.
# Play-in and playoffs sit outside the window. A regular_season label
# on those dates is rejected. 2025-26 matches the ESPN schedule fixture.
# 2020-21: https://www.nba.com/news/2020-21-nba-schedule-first-part-official-release
# 2021-22: https://www.nba.com/news/nba-releases-schedule-2021-22-season
# 2022-23: https://www.nba.com/news/nba-unveils-2022-23-regular-season-schedule
# 2023-24: https://www.nba.com/news/2023-24-nba-regular-season-schedule
# 2024-25: https://www.nba.com/news/2024-25-nba-regular-season-schedule
# 2025-26: https://www.nba.com/news/2025-26-nba-regular-season-schedule
REGULAR_SEASON_WINDOWS: dict[int, tuple[date, date]] = {
    2020: (date(2020, 12, 22), date(2021, 5, 16)),
    2021: (date(2021, 10, 19), date(2022, 4, 10)),
    2022: (date(2022, 10, 18), date(2023, 4, 9)),
    2023: (date(2023, 10, 24), date(2024, 4, 14)),
    2024: (date(2024, 10, 22), date(2025, 4, 13)),
    2025: (date(2025, 10, 21), date(2026, 4, 12)),
}

# Games on this date belong to 2026-27. The season integer 2026 is the same ban.
FIRST_EXCLUDED_DATE = date(2026, 10, 1)

# The 2020-21 Finals ended on 2021-07-20. Only that July maps to season 2020.
COVID_FINALS_START = date(2021, 7, 1)
COVID_FINALS_END = date(2021, 7, 31)

# Data owner, 2026-12-02. Both ends are inclusive.
REAL_OPENER_REGULAR_START = date(2026, 1, 27)
REAL_OPENER_REGULAR_END = date(2026, 3, 22)
PLAYOFF_REAL_OPENER_START = date(2026, 6, 3)
PLAYOFF_REAL_OPENER_END = date(2026, 6, 13)

LINE_CLASS_REAL_OPENER = "real_opener"
LINE_CLASS_PLACEHOLDER = "placeholder_first_seen_by_t"
LINE_CLASS_PLAYOFF_OPENER = "playoff_real_opener_out_of_scope"

PICK_SCORER = "spo164_edge_vs_line"

DOCUMENTED_EXPORT_COMMAND = (
    "ML_DATABASE_URL=postgresql://<user>@<host>:<port>/<db> "
    "python -m app.ml.build_dataset --dsn-env ML_DATABASE_URL "
    "--seasons 2020:2025 --hours-before-tip 3 --absence-source reported "
    "--out player_games.parquet"
)

_MARKETS = tuple(SUM_MARKETS) + tuple(BINARY_MARKETS)
_REQUIRED_COLUMNS = (
    "league",
    "season",
    "date",
    "bdl_game_id",
    "bdl_player_id",
    "season_type",
    "info_source",
)


class MultiseasonError(ValueError):
    """A multi-season row, feature list, or split breaks a line-free rule."""


@dataclass(frozen=True, slots=True)
class ScoreFold:
    """One score window and the training rows that are legal for it.

    ``train`` dates are strictly before the earliest ``score`` date.
    ``role`` is ``selection`` for 2024-25 and ``test_once`` for 2025-26.
    Both folds use the same training seasons.
    """

    name: str
    role: str
    train: pd.DataFrame
    score: pd.DataFrame


@dataclass(frozen=True, slots=True)
class MultiseasonSplit:
    """The one split. Playoffs and stand-in rows are counted and unused.

    ``ignored_before_window`` holds every row whose season integer is before
    2020. Those rows are set aside before the date-to-season map, so a
    2019-20 bubble date in August or October 2020 does not abort the split.
    A 2019-20 game can still sit inside a later row's last-10 columns,
    because the export builds those columns from earlier games before this
    split runs.
    """

    train: pd.DataFrame
    validation: pd.DataFrame
    test: pd.DataFrame
    excluded_not_regular: pd.DataFrame
    excluded_not_pregame: pd.DataFrame
    ignored_before_window: pd.DataFrame

    def folds(self) -> tuple[ScoreFold, ScoreFold]:
        """Return the validation fold and the test fold, in that order."""
        return (
            ScoreFold("validation", "selection", self.train, self.validation),
            ScoreFold("test", "test_once", self.train, self.test),
        )


def season_start_year(game_date: date) -> int:
    """Return the BDL start year of the season that contains ``game_date``.

    October, November, and December belong to the season that starts that
    calendar year. January through June belong to the season that started
    the previous October. July, August, and September are outside an
    Oct-Jun season, with one exception.

    2021-07-01 through 2021-07-31 belong to 2020-21. The Finals that season
    ended on 2021-07-20. A later July, including 2022-07-04, still raises.

    Args:
        game_date: The calendar date on the player-game row.

    Returns:
        The season integer stored on ``games.season``. 2024 means 2024-25.

    Raises:
        MultiseasonError: the month is July, August, or September, and the
            date is not in July 2021.
    """
    if COVID_FINALS_START <= game_date <= COVID_FINALS_END:
        return 2020
    if game_date.month >= 10:
        return game_date.year
    if game_date.month <= 6:
        return game_date.year - 1
    raise MultiseasonError(
        f"{game_date.isoformat()} is outside an Oct-Jun NBA season."
    )


def season_label(start_year: int) -> str:
    """Return the ``2020-21`` label for a BDL start year.

    Args:
        start_year: The year the season starts. 1999 returns ``1999-00``.

    Returns:
        The two-year label with a two-digit end year.
    """
    end = (start_year + 1) % 100
    return f"{start_year}-{end:02d}"


def line_class_for(game_date: date) -> str:
    """Return how a posted line on this date may be used.

    Regular-season dates from 2026-01-27 through 2026-03-22 are real
    openers. Playoff dates from 2026-06-03 through 2026-06-13 are real
    openers and are out of scope for this regular-season split. Every
    other date is a placeholder line, first seen by T.
    """
    if PLAYOFF_REAL_OPENER_START <= game_date <= PLAYOFF_REAL_OPENER_END:
        return LINE_CLASS_PLAYOFF_OPENER
    if REAL_OPENER_REGULAR_START <= game_date <= REAL_OPENER_REGULAR_END:
        return LINE_CLASS_REAL_OPENER
    return LINE_CLASS_PLACEHOLDER


def line_free_feature_names() -> tuple[str, ...]:
    """Return the shared line-free columns.

    This is :func:`app.ml.line_free.line_free_feature_names`. It is not a
    second list. Opening game odds and ``prop_line_<market>`` are not in it.
    """
    return _shared_line_free_feature_names()


def blocked_feature_names(names: Sequence[str]) -> tuple[str, ...]:
    """Return names :func:`app.ml.line_free.is_denied_feature` rejects.

    This function has no deny list of its own.
    """
    return tuple(name for name in names if is_denied_feature(name))


def line_free_matrix(
    frame: pd.DataFrame,
    names: Sequence[str] | None = None,
) -> tuple[np.ndarray, tuple[str, ...]]:
    """Return the numeric matrix for the line-free feature list.

    Extra columns on ``frame`` are not copied. Passing a prop, odds, or
    line name in ``names`` raises before any value is read into the matrix.

    Args:
        frame: Player-game rows. Identity and label columns may be present.
        names: Columns to lock. The default is :func:`line_free_feature_names`.

    Returns:
        The float array and the column names in that order.

    Raises:
        LineFreeError: ``names`` is not the shared line-free list.
    """
    chosen = tuple(line_free_feature_names() if names is None else names)
    assert_line_free_features(chosen)
    return numeric_matrix(frame, chosen), chosen


def injury_coverage_by_season(frame: pd.DataFrame) -> list[dict[str, object]]:
    """Return, per season, how many rows have an official injury value.

    A row counts when any official injury column is non-null. A zero is a
    real value. An all-null season has share 0. This is a count of the
    frame it is given. It does not query a database.

    Args:
        frame: Rows that carry a ``season`` column.

    Returns:
        One dict per season, sorted by the season integer.
    """
    if frame.empty or "season" not in frame.columns:
        return []
    records: list[dict[str, object]] = []
    grouped = frame.groupby(frame["season"].map(_season_int), sort=True)
    for season, group in grouped:
        rows = int(len(group))
        covered = official_coverage_count(group)
        records.append(
            {
                "season": int(season),
                "season_label": season_label(int(season)),
                "rows": rows,
                "rows_with_injury_value": covered,
                "share": (covered / rows) if rows else None,
            }
        )
    return records


def mae_vs_last10(records: Sequence[Mapping[str, object]]) -> dict[str, dict[str, object]]:
    """Return paired MAE of the model and of the naive baseline.

    A row counts for a sum market only when ``actual``, ``predicted``, and
    ``naive_last10`` are all present. The two means use that same set of
    rows. A missing baseline is left out of both means. It is not filled
    with zero. Binary markets are omitted.

    ``naive_last10`` is the last-10 mean, or the last-5 mean when last-10
    is empty. A paired row must be one of those shifted pre-game windows
    (earlier played games only, current game excluded). ``last10_pregame``
    true means every component came from a ``*_last_10`` column. A last-5
    fallback is accepted only when :func:`_shifted_last5` says the stored
    number is that shifted ``*_last_5`` window. A row that is neither
    window raises.

    Args:
        records: Prediction records from :func:`prediction_records`.

    Returns:
        One block per sum market, with ``mae``, ``naive_last10_mae``,
        ``row_count``, and ``last5_fallback_row_count``. The fallback
        count is how many paired rows used last-5 instead of last-10.
    """
    grouped: dict[str, list[Mapping[str, object]]] = {market: [] for market in SUM_MARKETS}
    for record in records:
        market = str(record["market"])
        if market in grouped:
            grouped[market].append(record)
    blocks: dict[str, dict[str, object]] = {}
    for market, rows in grouped.items():
        paired = [
            row
            for row in rows
            if _json_number(row.get("actual")) is not None
            and _json_number(row.get("predicted")) is not None
            and _json_number(row.get("naive_last10")) is not None
        ]
        if not paired:
            blocks[market] = {
                "mae": None,
                "naive_last10_mae": None,
                "row_count": 0,
                "last5_fallback_row_count": 0,
            }
            continue
        model_error = 0.0
        naive_error = 0.0
        fallback_rows = 0
        for row in paired:
            actual = _json_number(row["actual"])
            predicted = _json_number(row["predicted"])
            naive = _json_number(row["naive_last10"])
            assert actual is not None and predicted is not None and naive is not None
            window = _accepted_baseline_window(row, market)
            if window is None:
                raise MultiseasonError(
                    "the last-10 mean must be the shifted pre-game window"
                )
            if window == "last5":
                fallback_rows += 1
            model_error += abs(actual - predicted)
            naive_error += abs(actual - naive)
        count = len(paired)
        blocks[market] = {
            "mae": model_error / count,
            "naive_last10_mae": naive_error / count,
            "row_count": count,
            "last5_fallback_row_count": fallback_rows,
        }
    return blocks


def _recomputed_last10(row: Mapping[str, object], market: str) -> float | None:
    """Return the sum of ``*_last_10`` when every component column has a number.

    None means this row has nothing to recompute. A missing key, or a key
    whose cell is null, is that case. Callers then keep the flag-only
    path. A null cell is not filled with zero.
    """
    components = NAIVE_COMPONENTS.get(market)
    if not components:
        return None
    if any(f"{stat}_last_10" not in row for stat in components):
        return None
    total = 0.0
    for stat in components:
        value = _json_number(row.get(f"{stat}_last_10"))
        if value is None:
            return None
        total += value
    return total


def _accepted_baseline_window(row: Mapping[str, object], market: str) -> str | None:
    """Return ``last10`` or ``last5`` when the baseline is a shifted window.

    ``last10_pregame`` true, with no conflicting ``naive_window``, is the
    last-10 attestation from :func:`prediction_records`. When every
    ``*_last_10`` column on the row has a number, the stored
    ``naive_last10`` must match that sum within ``1e-9``. A mismatch is
    rejected. A row with no last-10 columns still uses the flag alone.
    A last-5 fallback is accepted only when :func:`_shifted_last5`
    confirms the columns. Anything else is rejected, including a last-5
    label whose number is not the shifted window.
    """
    label = row.get("naive_window")
    if row.get("last10_pregame") is True and label in (None, "last10"):
        recomputed = _recomputed_last10(row, market)
        if recomputed is not None:
            stored = _json_number(row.get("naive_last10"))
            if stored is None or not math.isclose(
                stored, recomputed, rel_tol=0.0, abs_tol=1e-9
            ):
                return None
        return "last10"
    if label in (None, "last5") and _shifted_last5(row, market):
        return "last5"
    return None


def _pick_group(record: Mapping[str, object]) -> str:
    """Return the line-class group for one prediction record.

    A record with ``line_class`` uses that label. Otherwise the date is
    mapped with :func:`line_class_for`. A record with neither lands in the
    placeholder group. Real openers and placeholder stamps never share a
    group.
    """
    label = record.get("line_class")
    if label in (
        LINE_CLASS_REAL_OPENER,
        LINE_CLASS_PLACEHOLDER,
        LINE_CLASS_PLAYOFF_OPENER,
    ):
        return str(label)
    raw_date = record.get("date")
    if raw_date is None:
        return LINE_CLASS_PLACEHOLDER
    return line_class_for(_as_date(raw_date))


def _plain_score(value: object) -> object:
    """Return JSON-safe numbers. A missing or infinite value becomes None."""
    if isinstance(value, dict):
        return {str(key): _plain_score(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain_score(item) for item in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        number = float(value)
        if math.isnan(number) or math.isinf(number):
            return None
        return number
    return value


def _player_game_count(rows: Sequence[Mapping[str, object]]) -> int:
    """Count player-games once. Twelve markets do not multiply the count."""
    keys = {
        (row.get("bdl_game_id"), row.get("bdl_player_id"), row.get("date"))
        for row in rows
    }
    return len(keys)


def _missing_cell(value: object) -> bool:
    """True when a cell is null or not a finite number."""
    if value is None or isinstance(value, bool):
        return True
    try:
        if pd.isna(value):
            return True
    except TypeError:
        pass
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return True
    return not math.isfinite(number)


def _shifted_last10(row: Mapping[str, object], market: str) -> bool:
    """True when every component of ``naive_last10`` came from ``*_last_10``.

    Those columns are the shifted pre-game window. A last-5 fallback, or a
    hand-built number with no last-10 column, is not that window.
    """
    components = NAIVE_COMPONENTS.get(market)
    if not components:
        return False
    return all(not _missing_cell(row.get(f"{stat}_last_10")) for stat in components)


def _shifted_last5(row: Mapping[str, object], market: str) -> bool:
    """True when ``naive_last10`` is the shifted last-5 fallback.

    Last-10 is empty for at least one component, and every component that
    lacks last-10 has ``*_last_5``. Those columns are the shifted pre-game
    window: earlier played games only, the current game excluded. A pure
    last-10 row is not this fallback. When the row stores ``naive_last10``,
    that number must equal the window sum. A hand-built number that does
    not match the columns is not the window.
    """
    components = NAIVE_COMPONENTS.get(market)
    if not components:
        return False
    used_fallback = False
    for stat in components:
        if not _missing_cell(row.get(f"{stat}_last_10")):
            continue
        if _missing_cell(row.get(f"{stat}_last_5")):
            return False
        used_fallback = True
    if not used_fallback:
        return False
    if "naive_last10" not in row:
        return True
    naive = _json_number(row.get("naive_last10"))
    expected = naive_projection(row, market)
    if naive is None or expected is None:
        return False
    return math.isclose(naive, expected, rel_tol=0.0, abs_tol=1e-9)


def _naive_window(row: Mapping[str, object], market: str) -> str | None:
    """Return which shifted window :func:`naive_projection` used.

    ``"last10"`` when every component has ``*_last_10``. ``"last5"`` when
    the projection is present and at least one component used ``*_last_5``
    because last-10 was empty. Null when a component has both windows
    empty, so the projection itself is null.
    """
    if market not in NAIVE_COMPONENTS:
        return None
    if _shifted_last10(row, market):
        return "last10"
    if _shifted_last5(row, market):
        return "last5"
    return None


def _window_columns(row: Mapping[str, object], market: str) -> dict[str, float | None]:
    """Copy the component windows so the baseline can be checked again.

    Only the stats that make this market's naive sum are copied. A missing
    cell stays null. It is not filled with zero.
    """
    components = NAIVE_COMPONENTS.get(market)
    if not components:
        return {}
    copied: dict[str, float | None] = {}
    for stat in components:
        copied[f"{stat}_last_10"] = _json_number(row.get(f"{stat}_last_10"))
        copied[f"{stat}_last_5"] = _json_number(row.get(f"{stat}_last_5"))
    return copied


def _books_from_quotes(cell: object) -> list[dict[str, object]] | None:
    """Parse one quote cell. None means the row has no quote payload.

    A list of book objects is used as-is. A JSON string is parsed. A
    missing cell is a skip, not a stored American price.
    """
    if cell is None:
        return None
    if isinstance(cell, str):
        text = cell.strip()
        if not text:
            return None
        try:
            parsed: object = json.loads(text)
        except json.JSONDecodeError as exc:
            raise MultiseasonError("a prop book quote cell is not JSON") from exc
    elif isinstance(cell, list):
        parsed = cell
    else:
        try:
            if pd.isna(cell):
                return None
        except TypeError:
            pass
        raise MultiseasonError("a prop book quote cell is not a list")
    if not isinstance(parsed, list):
        raise MultiseasonError("a prop book quote cell is not a list")
    books: list[dict[str, object]] = []
    for item in parsed:
        if not isinstance(item, dict):
            raise MultiseasonError("a prop book quote is not an object")
        books.append(item)
    return books


def _bet_line(row: Mapping[str, object]) -> float:
    """Return the evaluation line, or NaN when the row has none."""
    raw = row.get("evaluation_line", row.get("line"))
    if _missing_cell(raw):
        return float("nan")
    return float(raw)  # type: ignore[arg-type]


def _posted_prices(row: Mapping[str, object]) -> tuple[float | None, float | None, bool]:
    """Price one pick from books that posted the bet line.

    Stored American columns are ignored. No quote payload, or no book on
    that exact line, is an unposted skip.
    """
    books = _books_from_quotes(row.get("book_quotes"))
    if books is None:
        return None, None, False
    return prices_at_posted_line(books, _bet_line(row))


def _edge_frame(rows: Sequence[Mapping[str, object]]) -> pd.DataFrame:
    """Build the columns :func:`evaluate_edge_picks` requires.

    ``line`` is ``evaluation_line``. ``over_price`` and ``under_price``
    are the values :func:`prices_at_posted_line` just returned. Stored
    American columns are not read. Neither price is a training feature.
    """
    return pd.DataFrame(
        {
            "game_date": [row.get("date") or row.get("game_date") for row in rows],
            "prediction": [row.get("predicted", row.get("prediction")) for row in rows],
            "line": [row.get("evaluation_line", row.get("line")) for row in rows],
            "actual": [row.get("actual") for row in rows],
            "over_price": [row.get("posted_over") for row in rows],
            "under_price": [row.get("posted_under") for row in rows],
        }
    )


def _grid_margins(grid: object) -> list[float]:
    """Margin numbers from a choice grid. Score dicts and bare numbers both count."""
    if not isinstance(grid, list):
        return []
    values: list[float] = []
    for item in grid:
        if isinstance(item, dict) and "margin" in item:
            values.append(float(item["margin"]))
        elif isinstance(item, (int, float)) and not isinstance(item, bool):
            values.append(float(item))
    return values


def _stamp_shared_margin(scored: dict[str, object], choice: Mapping[str, object] | None) -> None:
    """Record the margin grid and whether the choice sits on a grid end.

    Groups that receive a margin already chosen elsewhere keep that grid.
    ``hit_grid_edge`` is true when the margin is the low or high end of a
    grid with more than one point. A one-point fallback grid is not an edge.
    """
    stored = dict(scored.get("margin_choice") or {})
    if choice is not None:
        stored["grid"] = list(choice.get("grid") or [])
    margins = _grid_margins(stored.get("grid"))
    hit = margin_hit_grid_edge(
        float(scored["margin"]),  # type: ignore[arg-type]
        margins,
        scaled=len(margins) > 1,
    )
    stored["hit_grid_edge"] = hit
    scored["margin_choice"] = stored
    scored["hit_grid_edge"] = hit
    scored["margin_hit_grid_edge"] = hit


def _fallback_choice() -> dict[str, object]:
    """Margin 0 when no validation row can choose. The flag matches the edge study."""
    return {
        "margin": 0.0,
        "used_fallback": True,
        "grid": [],
        "rows": "train",
        "rule": "no validation row chose a margin",
        "hit_grid_edge": False,
    }


def _score_market(
    market: str,
    market_rows: Sequence[Mapping[str, object]],
    margins: dict[str, float],
    choices: dict[str, dict[str, object]],
    *,
    learn_margin: bool,
) -> dict[str, object]:
    """Score one market. An unposted line is skipped and counted."""
    priced: list[dict[str, object]] = []
    skips = 0
    for row in market_rows:
        over, under, posted = _posted_prices(row)
        if not posted:
            skips += 1
            continue
        priced.append({**dict(row), "posted_over": over, "posted_under": under})
    if not priced:
        choice = _fallback_choice() if learn_margin else dict(choices.get(market) or _fallback_choice())
        margin = 0.0 if learn_margin else float(margins.get(market, 0.0))
        if learn_margin:
            margins[market] = margin
            choices[market] = choice
        block: dict[str, object] = {
            "market": market,
            "margin": margin,
            "margin_choice": choice,
            "model": {"n_picks": 0, "n_priced": 0},
            "test_rows": 0,
            "unposted_line_skips": skips,
        }
        _stamp_shared_margin(block, choices.get(market))
        return block
    frame = _edge_frame(priced)
    if learn_margin:
        mask = [str(row.get("fold")) == "validation" for row in priced]
        if any(mask):
            scored = evaluate_edge_picks(
                frame,
                train_mask=mask,
                market=market,
                seed=DEFAULT_SEED,
            )
        else:
            scored = evaluate_edge_picks(
                frame,
                margin=0.0,
                market=market,
                seed=DEFAULT_SEED,
            )
            scored["margin"] = 0.0
            scored["margin_choice"] = _fallback_choice()
        margins[market] = float(scored["margin"])
        choices[market] = dict(scored["margin_choice"])
        _stamp_shared_margin(scored, choices[market])
    else:
        scored = evaluate_edge_picks(
            frame,
            margin=margins.get(market, 0.0),
            market=market,
            seed=DEFAULT_SEED,
        )
        _stamp_shared_margin(scored, choices.get(market))
    scored["unposted_line_skips"] = skips
    return scored


def _score_one_group(
    rows: Sequence[Mapping[str, object]],
    margins: dict[str, float],
    choices: dict[str, dict[str, object]],
    *,
    learn_margin: bool,
) -> dict[str, object]:
    """Score one line-class group, one sum market at a time."""
    if not rows:
        return {"status": "empty", "scorer": PICK_SCORER, "row_count": 0, "markets": {}}
    by_market: dict[str, list[Mapping[str, object]]] = {}
    for row in rows:
        market = str(row.get("market", ""))
        if market in SUM_MARKETS:
            by_market.setdefault(market, []).append(row)
    markets: dict[str, object] = {}
    for market, market_rows in by_market.items():
        markets[market] = _plain_score(
            _score_market(
                market,
                market_rows,
                margins,
                choices,
                learn_margin=learn_margin,
            )
        )
    return {
        "scorer": PICK_SCORER,
        "row_count": _player_game_count(rows),
        "markets": markets,
    }


def _score_groups_with_edge(
    buckets: dict[str, list[Mapping[str, object]]],
) -> dict[str, object]:
    """Choose the margin on placeholder validation rows, then score the other groups."""
    margins: dict[str, float] = {}
    choices: dict[str, dict[str, object]] = {}
    scored = {
        name: _score_one_group(
            buckets[name],
            margins,
            choices,
            learn_margin=name == LINE_CLASS_PLACEHOLDER,
        )
        for name in (
            LINE_CLASS_PLACEHOLDER,
            LINE_CLASS_REAL_OPENER,
            LINE_CLASS_PLAYOFF_OPENER,
        )
    }
    return {
        "scorer": PICK_SCORER,
        "groups": {
            LINE_CLASS_REAL_OPENER: scored[LINE_CLASS_REAL_OPENER],
            LINE_CLASS_PLACEHOLDER: scored[LINE_CLASS_PLACEHOLDER],
            LINE_CLASS_PLAYOFF_OPENER: scored[LINE_CLASS_PLAYOFF_OPENER],
        },
    }


def attach_pick_scores(
    records: Sequence[Mapping[str, object]],
    evaluator: Callable[[Sequence[Mapping[str, object]]], Mapping[str, object]] | None = None,
) -> dict[str, object]:
    """Hand each line-class group to the pick evaluator on its own.

    Real regular-season openers (2026-01-27 through 2026-03-22) and
    placeholder stamps are never passed to the evaluator in one call, and
    their results stay in separate groups. The default evaluator is
    :func:`app.ml.edge_picks.evaluate_edge_picks`. The margin is chosen on
    the placeholder group's validation rows, then reused. Prices come from
    :func:`app.ml.prop_lines.prices_at_posted_line` on ``book_quotes``.
    A line no book posted is skipped and counted. The line is read only
    here, as ``evaluation_line``. It is not a training column.

    Args:
        records: One record per player-game and market.
        evaluator: Callable that scores one group. ``None`` uses the edge
            scorer. An empty group is not passed to a custom callable.

    Returns:
        A mapping with one result per line class. There is no number that
        mixes the groups.
    """
    buckets: dict[str, list[Mapping[str, object]]] = {
        LINE_CLASS_REAL_OPENER: [],
        LINE_CLASS_PLACEHOLDER: [],
        LINE_CLASS_PLAYOFF_OPENER: [],
    }
    for record in records:
        buckets[_pick_group(record)].append(record)
    if evaluator is None:
        return _score_groups_with_edge(buckets)
    groups: dict[str, object] = {}
    for name, rows in buckets.items():
        if not rows:
            groups[name] = {
                "status": "empty",
                "scorer": PICK_SCORER,
                "row_count": 0,
            }
            continue
        scored = dict(evaluator(rows))
        scored["row_count"] = len(rows)
        groups[name] = scored
    return {"groups": groups}


def _reject_regular_season_outside_window(day: date, season: int) -> None:
    """Raise when a regular_season label falls outside that season's window.

    The window is the NBA.com regular-season opener through the last
    regular-season date. Play-in and Finals dates are outside it. A
    playoff label is not checked here. July 2021 keeps the Finals
    sentence because that month is the 2020-21 Finals, not a later July.
    """
    window = REGULAR_SEASON_WINDOWS.get(season)
    if window is None:
        raise MultiseasonError(
            f"season {season} has no regular-season window. "
            "The split covers 2020-21 through 2025-26."
        )
    start, end = window
    if start <= day <= end:
        return
    if season == 2020 and COVID_FINALS_START <= day <= COVID_FINALS_END:
        raise MultiseasonError(
            f"{day.isoformat()} is outside the 2020-21 regular-season window. "
            "July 2021 is the Finals. A regular_season label on that date is rejected."
        )
    raise MultiseasonError(
        f"{day.isoformat()} is outside the {season_label(season)} regular-season window "
        f"({start.isoformat()} through {end.isoformat()})."
    )


def split_multiseason(frame: pd.DataFrame, *, league: str = "nba") -> MultiseasonSplit:
    """Split player-game rows into train, validation, and one test.

    Only ``league == "nba"`` is accepted. A row enters train when it is
    regular season, ``info_source`` is ``pregame``, and its season is 2020,
    2021, 2022, or 2023. Season 2024 is validation. Season 2025 is the test.
    A season integer before 2020 is counted as ignored before any
    date-to-season map, so a 2019-20 bubble date does not raise. From 2020
    on, the date must fall in the season named by the season integer,
    including 2021-07-01 through 2021-07-31 for season 2020. Season 2026,
    and any date on or after 2026-10-01, raises. The row is not dropped
    and does not enter a fold.

    Args:
        frame: One row per player-game, with the export's identity columns.
        league: The only accepted league. The default is ``nba``.

    Returns:
        The split. Training dates are strictly before each score window.

    Raises:
        MultiseasonError: the league is not ``nba``, a required column is
            missing, a 2026-27 row is present, a date disagrees with its
            season, a player-game is duplicated, the train window is empty,
            or a fold would train on a date at or after its first score date.
    """
    if league != "nba":
        raise MultiseasonError("the split accepts league 'nba' only")
    missing = [name for name in _REQUIRED_COLUMNS if name not in frame.columns]
    if missing:
        raise MultiseasonError("frame is missing columns: " + ", ".join(missing))
    if frame.empty:
        raise MultiseasonError("the training split has no rows")
    for value in frame["league"].tolist():
        if not isinstance(value, str) or value != league:
            raise MultiseasonError(f"league must be 'nba'. Got {value!r}.")

    seasons: list[int] = []
    dates: list[date] = []
    for season_value, date_value in zip(
        frame["season"].tolist(),
        frame["date"].tolist(),
        strict=True,
    ):
        season = _season_int(season_value)
        day = _as_date(date_value)
        if season >= EXCLUDED_SEASON or day >= FIRST_EXCLUDED_DATE:
            raise MultiseasonError(
                "2026-27 is not read, trained, or scored. "
                f"season {season} date {day.isoformat()} cannot enter a fold."
            )
        # A season before 2020 is unused. Do not map its date. The 2019-20
        # bubble ran into August and October 2020, which the Oct-Jun map
        # would reject or assign to 2020.
        if season < MULTISEASON_LINE_FREE_START:
            seasons.append(season)
            dates.append(day)
            continue
        mapped = season_start_year(day)
        if mapped != season:
            raise MultiseasonError(
                f"{day.isoformat()} belongs to {season_label(mapped)} "
                f"but the row says season {season}."
            )
        seasons.append(season)
        dates.append(day)

    work = frame.copy()
    work["_season"] = seasons
    work["_date"] = dates
    _assert_unique_player_games(work)
    # Seasons before 2020 are ignored later. Do not apply the regular-season
    # window to them, including a July 2021 label on a 2019 row.
    for day, season_type, season in zip(
        work["_date"].tolist(),
        work["season_type"].astype(str).tolist(),
        work["_season"].tolist(),
        strict=True,
    ):
        if int(season) < MULTISEASON_LINE_FREE_START:
            continue
        if season_type != HEADLINE_SEASON_TYPE:
            continue
        _reject_regular_season_outside_window(day, int(season))

    before_window = work["_season"] < MULTISEASON_LINE_FREE_START
    ignored = work.loc[before_window]
    later = work.loc[~before_window]
    regular = later["season_type"].astype(str) == HEADLINE_SEASON_TYPE
    excluded_not_regular = later.loc[~regular]
    rest = later.loc[regular]
    pregame = rest["info_source"].astype(str) == HEADLINE_INFO_SOURCE
    excluded_not_pregame = rest.loc[~pregame]
    eligible = rest.loc[pregame]

    train = eligible.loc[eligible["_season"].isin(TRAIN_SEASONS)]
    validation = eligible.loc[eligible["_season"] == VALIDATION_SEASON]
    test = eligible.loc[eligible["_season"] == TEST_SEASON]
    _assert_train_before_score(train, validation, "validation")
    _assert_train_before_score(train, test, "test")
    if not validation.empty and not test.empty:
        latest_validation = max(validation["_date"].tolist())
        earliest_test = min(test["_date"].tolist())
        if latest_validation >= earliest_test:
            raise MultiseasonError(
                "validation dates overlap the test. "
                f"{latest_validation.isoformat()} is not before {earliest_test.isoformat()}."
            )
    if train.empty:
        raise MultiseasonError("the training split has no rows")

    return MultiseasonSplit(
        train=_public(train),
        validation=_public(validation),
        test=_public(test),
        excluded_not_regular=_public(excluded_not_regular),
        excluded_not_pregame=_public(excluded_not_pregame),
        ignored_before_window=_public(ignored),
    )


def prediction_records(
    fold: ScoreFold,
    fitted: FittedBaseline,
    names: Sequence[str],
) -> list[dict[str, object]]:
    """Predict every score row with the line-free matrix.

    The prop line, when the export has ``prop_line_<market>``, is copied
    onto ``evaluation_line`` after the matrix is built. ``line_is_feature``
    is false on every record.

    ``naive_last10`` is the last-10 mean. When ``naive_window`` is
    ``"last5"``, that same field holds the last-5 fallback instead.
    ``naive_window`` is ``"last10"``, ``"last5"``, or null when a
    component has no window. ``last10_pregame`` stays true only when
    every component came from ``*_last_10``. The component window cells
    are copied onto the record so a later check can tell a shifted
    last-5 from a hand-built number.

    Args:
        fold: A fold from :meth:`MultiseasonSplit.folds`.
        fitted: Models from :func:`fit_arm` on that fold's training rows.
        names: The line-free feature list used at fit time.

    Returns:
        One record per score row and catalog market.

    Raises:
        MultiseasonError: a label column is missing, or ``names`` is not
            a line-free list.
    """
    frame = fold.score
    if frame.empty:
        return []
    for market in _MARKETS:
        if f"y_{market}" not in frame.columns:
            raise MultiseasonError(f"score rows have no y_{market}")
    array, chosen = line_free_matrix(frame, names)
    matrix = _take_columns(array, chosen, fitted.features_actually_fit)
    predicted_by_market: dict[str, np.ndarray] = {}
    for market in SUM_MARKETS:
        predicted_by_market[market] = _predict_regression(fitted.models[market], matrix)
    for market in BINARY_MARKETS:
        predicted_by_market[market] = _predict_probability(fitted.models[market], matrix)

    records: list[dict[str, object]] = []
    for index, row in enumerate(frame.to_dict(orient="records")):
        day = _as_date(row["date"])
        season = _season_int(row["season"])
        for market in _MARKETS:
            line_column = f"prop_line_{market}"
            naive = naive_projection(row, market) if market in NAIVE_COMPONENTS else None
            quote_column = prop_book_quotes_column(market)
            record: dict[str, object] = {
                "league": str(row["league"]),
                "season": season,
                "season_label": season_label(season),
                "date": day.isoformat(),
                "bdl_game_id": int(row["bdl_game_id"]),
                "bdl_player_id": int(row["bdl_player_id"]),
                "market": market,
                "fold": fold.name,
                "fold_role": fold.role,
                "predicted": _json_number(predicted_by_market[market][index]),
                "actual": _json_number(row.get(f"y_{market}")),
                "naive_last10": _json_number(naive),
                "naive_window": _naive_window(row, market),
                "last10_pregame": _shifted_last10(row, market),
                "evaluation_line": _json_number(row.get(line_column)),
                "book_quotes": row.get(quote_column),
                "line_class": line_class_for(day),
                "line_is_feature": False,
            }
            record.update(_window_columns(row, market))
            records.append(record)
    return records


def line_class_counts(records: Sequence[Mapping[str, object]]) -> dict[str, dict[str, int]]:
    """Count player-games in each fold by line class.

    A player-game is counted once, on its first market, so twelve markets
    do not multiply the count.
    """
    counts: dict[str, dict[str, int]] = {}
    seen: set[tuple[object, ...]] = set()
    for record in records:
        key = (record["fold"], record["bdl_game_id"], record["bdl_player_id"])
        if key in seen:
            continue
        seen.add(key)
        fold_counts = counts.setdefault(str(record["fold"]), {})
        label = str(record["line_class"])
        fold_counts[label] = fold_counts.get(label, 0) + 1
    return counts


def assert_frame_season_span(frame: pd.DataFrame) -> None:
    """Raise when ``frame`` contains season 2026 or a later season.

    The check reads the season column. It does not compare the constants
    alone. A season before 2020 may be present. The split counts it as
    ignored and does not train on it. The frame must also contain at least
    one season from 2020-21 through 2025-26.

    Args:
        frame: Player-game rows with a ``season`` column.

    Raises:
        MultiseasonError: the season column is missing, a season is 2026
            or later, or no scored season is present.
    """
    if frame.empty or "season" not in frame.columns:
        raise MultiseasonError("frame has no season column")
    seasons = [_season_int(value) for value in frame["season"].tolist()]
    for season in seasons:
        if season >= EXCLUDED_SEASON:
            raise MultiseasonError(
                "2026-27 is not read, trained, or scored. "
                f"The frame includes season {season}."
            )
    if not any(
        MULTISEASON_LINE_FREE_START <= season <= MULTISEASON_LINE_FREE_END
        for season in seasons
    ):
        raise MultiseasonError("the frame has no season from 2020-21 through 2025-26")


def _frame_season_span(frame: pd.DataFrame) -> dict[str, object]:
    """Return the seasons actually present, plus the scored min and max."""
    seasons = sorted({_season_int(value) for value in frame["season"].tolist()})
    scored = [
        season
        for season in seasons
        if MULTISEASON_LINE_FREE_START <= season <= MULTISEASON_LINE_FREE_END
    ]
    return {
        "season_start": scored[0] if scored else None,
        "season_end": scored[-1] if scored else None,
        "seasons_in_frame": seasons,
    }


def validation_stop_gate(
    validation_mae: Mapping[str, Mapping[str, object]],
) -> dict[str, object]:
    """Decide whether the test fold may be scored.

    A sum market is comparable when it has at least one paired row and both
    MAE numbers are present. The gate fails when every comparable market
    has a model MAE strictly greater than the naive baseline MAE (last-10,
    or the shifted last-5 fallback). A tie does not
    fail the gate. The legal synthetic fixture is worse on points and tied
    on the other markets, so it does not stop.

    Args:
        validation_mae: The ``mae_vs_last10`` block for the validation fold.

    Returns:
        ``failed``, the comparable markets, and the markets that are worse.
    """
    comparable: list[str] = []
    worse: list[str] = []
    for market, block in validation_mae.items():
        count = int(block.get("row_count") or 0)
        model = block.get("mae")
        naive = block.get("naive_last10_mae")
        if count == 0 or model is None or naive is None:
            continue
        comparable.append(str(market))
        if float(model) > float(naive):
            worse.append(str(market))
    return {
        "failed": bool(comparable) and len(worse) == len(comparable),
        "comparable_markets": comparable,
        "worse_than_last10": worse,
        "rule": (
            "Stop before the test when every comparable sum market "
            "has a model MAE greater than the naive baseline MAE "
            "(last-10, or the shifted last-5 fallback)."
        ),
    }


def score_validation_fold(
    split: MultiseasonSplit,
    fitted: FittedBaseline,
    names: Sequence[str],
) -> list[dict[str, object]]:
    """Score 2024-25. This call does not read the test fold."""
    return prediction_records(split.folds()[0], fitted, names)


def score_test_fold(
    split: MultiseasonSplit,
    fitted: FittedBaseline,
    names: Sequence[str],
) -> list[dict[str, object]]:
    """Score 2025-26 once. Call this only after the validation gate passes."""
    return prediction_records(split.folds()[1], fitted, names)


def run_multiseason(
    frame: pd.DataFrame,
    *,
    seed: int = SEED,
    command: str = "",
    code_version: str | None = None,
) -> dict[str, object]:
    """Fit the line-free family and write prediction records plus MAE.

    The seasons in ``frame`` are checked first, so a 2026-27 row fails
    before a fold is built. Validation is scored on its own. The test is
    a second call, and only when the validation gate does not fail.
    Hyperparameters are the locked family. They are not searched on
    2024-25. Any margin chosen there is chosen on placeholder lines.
    Pick scores use the edge scorer, in separate line-class groups.
    The margin is chosen on placeholder validation rows.

    Args:
        frame: A dataset export, or the same columns in a data frame.
        seed: Random seed passed to the existing model family.
        command: The invocation to store. Passwords are masked.
        code_version: Hex or ``v1.2.3`` text. Anything else is stored as
            ``unknown``, and a URL password is masked.

    Returns:
        ``predictions`` and ``provenance``. Provenance includes MAE against
        the last-10 mean and the injury coverage of the folded rows.

    Raises:
        MultiseasonError: the span or the split is illegal, the baseline
            is not a shifted pre-game last-10 or last-5 window, or
            validation or test has no rows.
        LineFreeError: the feature list is not line-free.
    """
    assert_frame_season_span(frame)
    names = line_free_feature_names()
    assert_line_free_features(names)
    split = split_multiseason(frame)
    if split.validation.empty or split.test.empty:
        raise MultiseasonError(
            "validation and test each need at least one pregame regular-season row"
        )
    fitted = fit_arm(split.train, names, seed)
    validation_records = score_validation_fold(split, fitted, names)
    validation_mae = mae_vs_last10(validation_records)
    gate = validation_stop_gate(validation_mae)
    test_records: list[dict[str, object]] = []
    if not gate["failed"]:
        test_records = score_test_fold(split, fitted, names)
    records = validation_records + test_records
    folded = pd.concat([split.train, split.validation, split.test], ignore_index=True)
    provenance: dict[str, object] = {
        "ticket": "SPO-168",
        "model": "line_free_multiseason",
        "ran_against_database": False,
        "real_data": "PENDING",
        "command": mask_command_string(command),
        "code_version": _stored_code_version(code_version) if code_version else "unknown",
        "seed": seed,
        "t_rule": T_RULE,
        "dataset_export_span": _frame_season_span(frame),
        "dataset_export_command": mask_command_string(DOCUMENTED_EXPORT_COMMAND),
        "split_choice": "train_2020_21_through_2023_24_validate_2024_25_test_2025_26_once",
        "split": _split_summary(split),
        "features": list(names),
        "feature_count": len(names),
        "features_actually_fit": list(fitted.features_actually_fit),
        "features_dropped_all_missing_in_train": list(fitted.features_dropped_all_missing_in_train),
        "injury_coverage_by_season": injury_coverage_by_season(folded),
        "mae_vs_last10": {
            "validation": validation_mae,
            "test": mae_vs_last10(test_records),
        },
        "validation_stop_gate": gate,
        "test_scored": not bool(gate["failed"]),
        "margin_chosen_on_placeholder_lines": True,
        "line_class_counts": line_class_counts(records),
        "pick_scores": attach_pick_scores(records),
        "prediction_count": len(records),
        "hyperparameters_searched": False,
        "pick_metrics_computed": True,
    }
    return {"predictions": records, "provenance": provenance}


def _split_summary(split: MultiseasonSplit) -> dict[str, object]:
    """Counts and date bounds for the three windows and the unused rows."""
    return {
        "train": _window_summary(split.train, "train"),
        "validation": _window_summary(split.validation, "selection"),
        "test": _window_summary(split.test, "test_once"),
        "excluded_not_regular_rows": int(len(split.excluded_not_regular)),
        "excluded_not_pregame_rows": int(len(split.excluded_not_pregame)),
        "ignored_before_window_rows": int(len(split.ignored_before_window)),
    }


def _window_summary(frame: pd.DataFrame, role: str) -> dict[str, object]:
    if frame.empty:
        return {
            "role": role,
            "rows": 0,
            "seasons": [],
            "season_labels": [],
            "first_date": None,
            "last_date": None,
        }
    seasons = sorted({_season_int(value) for value in frame["season"].tolist()})
    days = sorted(_as_date(value) for value in frame["date"].tolist())
    return {
        "role": role,
        "rows": int(len(frame)),
        "seasons": seasons,
        "season_labels": [season_label(season) for season in seasons],
        "first_date": days[0].isoformat(),
        "last_date": days[-1].isoformat(),
    }


def _assert_train_before_score(train: pd.DataFrame, score: pd.DataFrame, fold: str) -> None:
    if train.empty or score.empty:
        return
    latest = max(train["_date"].tolist())
    earliest = min(score["_date"].tolist())
    if latest >= earliest:
        raise MultiseasonError(
            f"the {fold} fold trains on {latest.isoformat()}, "
            f"which is not before its first score date {earliest.isoformat()}."
        )


def _assert_unique_player_games(frame: pd.DataFrame) -> None:
    keys: list[tuple[str, int, int, int]] = []
    for league, season, game, player in zip(
        frame["league"].tolist(),
        frame["_season"].tolist(),
        frame["bdl_game_id"].tolist(),
        frame["bdl_player_id"].tolist(),
        strict=True,
    ):
        keys.append(
            (
                str(league),
                int(season),
                _require_int(game, "bdl_game_id"),
                _require_int(player, "bdl_player_id"),
            )
        )
    if len(keys) != len(set(keys)):
        raise MultiseasonError("duplicate player-game")


def _public(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.drop(columns=["_season", "_date"]).reset_index(drop=True)


def _season_int(value: object) -> int:
    if isinstance(value, bool) or value is None:
        raise MultiseasonError(f"season {value!r} is not an integer year")
    try:
        if pd.isna(value):
            raise MultiseasonError("a row has no season")
    except TypeError:
        pass
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise MultiseasonError(f"season {value!r} is not an integer year") from exc


def _require_int(value: object, name: str) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise MultiseasonError(f"{name} {value!r} is not an integer") from exc


def _as_date(value: object) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        raise MultiseasonError("a row has no game date")
    try:
        if pd.isna(value):
            raise MultiseasonError("a row has no game date")
    except TypeError:
        pass
    text = str(value).strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        try:
            return date.fromisoformat(text[:10])
        except ValueError as exc:
            raise MultiseasonError(f"game date {value!r} is not a calendar date") from exc
    raise MultiseasonError(f"game date {value!r} is not a calendar date")


def _json_number(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        if pd.isna(value):
            return None
    except TypeError:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number
