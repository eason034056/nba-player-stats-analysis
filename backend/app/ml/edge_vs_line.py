"""Score a line-free stat model by its edge against the prop line.

The target is the actual stat. The features are
:func:`app.ml.line_free.line_free_feature_names`. The line is not a
feature and not a target. After the prediction exists, the edge is
``prediction - line``. Bets, ROI, and the eligibility candidate come from
:func:`app.ml.edge_picks.evaluate_edge_picks`.

Regime (a) is the SPO-162 cutoff split. Regime (b) refits each week inside
the real-opener window. This command does not open a database and does not
train on a season before 2024 or on 2026-27.

Run from ``backend/``::

    DATABASE_URL="" python -m app.ml.edge_vs_line \\
        --dataset tests/fixtures/spo164/dataset.json \\
        --synthetic \\
        --out ../docs/decisions/SPO-164/synthetic_metrics.json \\
        --report ../docs/decisions/SPO-164/synthetic_report.md \\
        --eligibility-out ../docs/decisions/SPO-164/synthetic_eligibility.json
"""

from __future__ import annotations

import argparse
import json
import math
import shlex
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import HistGradientBoostingRegressor

from app.ml.ablation_injury import (
    AblationError,
    _p_out_column,
    numeric_matrix,
    official_coverage_count,
)
from app.ml.baseline import (
    BINARY_MARKETS,
    NAIVE_COMPONENTS,
    SUM_MARKETS,
    BaselineError,
    _numeric_array,
    label_column,
)
from app.ml.edge_picks import (
    BREAKEVEN_HIT_RATE,
    DEFAULT_DRAWS,
    DEFAULT_SEED,
    assign_picks,
    choose_margin,
    comparison_mae,
    evaluate_edge_picks,
    holm_adjust,
    summarize_picks,
)
from app.ml.labels import CATALOG_MARKETS
from app.ml.line_free import assert_line_free_features, line_free_feature_names
from app.ml.prop_lines import (
    prices_at_posted_line,
    prop_book_quotes_column,
    prop_line_column,
    prop_over_odds_column,
    prop_under_odds_column,
)
from app.ml.retrain_two_seasons import (
    DateWindow,
    RetrainError,
    as_date,
    assert_nba_league,
    assert_no_future_season,
    date_in_windows,
    parse_real_opener_windows,
    resolve_code_version,
    split_two_seasons,
)
from app.ml.train_baseline import REGRESSOR_PARAMS, _missing_columns, _params, _take_columns, load_dataset

BLOCK_DAYS = 7
INJURY_NOTE = (
    "Injury rows in the history database do not have player ids yet, so "
    "these columns may be near-empty. The shares below are coverage only. "
    "They are not an injury effect."
)


class EdgeStudyError(ValueError):
    """The edge study cannot fit or score this export."""


# Multiples of one market's training residual SD. Not a shared stat unit.
MARGIN_MULTIPLES: tuple[float, ...] = (0.0, 0.5, 1.0)


@dataclass(frozen=True, slots=True)
class EdgeFit:
    """One line-free fit. ``models`` is None for a sum market with no labels."""

    models: dict[str, HistGradientBoostingRegressor | None]
    feature_names: tuple[str, ...]
    features_actually_fit: tuple[str, ...]
    features_dropped_all_missing_in_train: tuple[str, ...]
    seed: int


def calendar_weeks(start: date, end: date, block_days: int = BLOCK_DAYS) -> tuple[tuple[date, date], ...]:
    """Return inclusive week blocks covering ``start`` through ``end``.

    Each block is ``block_days`` long except the last block, which stops
    on ``end``. The first block is training history for the later blocks.
    """
    if block_days < 1:
        raise EdgeStudyError("week length must be at least 1 day")
    if start > end:
        raise EdgeStudyError("week window ends before it starts")
    weeks: list[tuple[date, date]] = []
    cursor = start
    while cursor <= end:
        week_end = min(cursor + timedelta(days=block_days - 1), end)
        weeks.append((cursor, week_end))
        cursor = week_end + timedelta(days=1)
    return tuple(weeks)


def training_and_test_masks(
    dates: Sequence[date],
    test_start: date,
    test_end: date,
) -> tuple[np.ndarray, np.ndarray]:
    """Return train and test masks for one walk-forward week.

    Train is every date strictly before ``test_start``. Test is
    ``test_start`` through ``test_end``, both ends inclusive. A training
    date on the test week raises.

    Raises:
        EdgeStudyError: a training date is not strictly before every test date.
    """
    values = list(dates)
    train = np.array([value < test_start for value in values], dtype=bool)
    test = np.array([test_start <= value <= test_end for value in values], dtype=bool)
    if bool(train.any()) and bool(test.any()):
        train_dates = [value for value, flag in zip(values, train, strict=True) if flag]
        test_dates = [value for value, flag in zip(values, test, strict=True) if flag]
        if max(train_dates) >= min(test_dates):
            raise EdgeStudyError(
                "walk-forward train date is not strictly before the test week: "
                f"max train {max(train_dates).isoformat()} and min test "
                f"{min(test_dates).isoformat()}"
            )
    return train, test


def fit_edge_models(train: pd.DataFrame, seed: int) -> EdgeFit:
    """Fit one regressor per sum market on the actual stat.

    The matrix is the line-free list only. A denied column raises before
    the tree is fit. A column that is missing on every training row is
    dropped, and the kept names are checked again. Binary markets are not
    fit. The line is not a target.

    Raises:
        EdgeStudyError: the rows are not a legal training set, or the
            feature list is not line-free.
    """
    if train.empty:
        raise EdgeStudyError("the training split has no rows")
    try:
        assert_no_future_season(train, role="training")
    except Exception as exc:
        raise EdgeStudyError(str(exc)) from exc
    if not (train["info_source"].astype(str) == "pregame").all():
        raise EdgeStudyError("training rows must be info_source pregame")
    if not (train["season_type"].astype(str) == "regular_season").all():
        raise EdgeStudyError("training rows must be regular_season")
    names = line_free_feature_names()
    assert_line_free_features(names)
    try:
        full = numeric_matrix(train, names)
    except AblationError as exc:
        raise EdgeStudyError(str(exc)) from exc
    kept, dropped = _missing_columns(full, names)
    assert_line_free_features(kept)
    if not kept:
        raise EdgeStudyError("every line-free feature is missing on every training row")
    matrix = _take_columns(full, names, kept)
    models: dict[str, HistGradientBoostingRegressor | None] = {}
    for market in SUM_MARKETS:
        y = label_column(train, market)
        mask = ~np.isnan(y)
        if int(mask.sum()) == 0:
            models[market] = None
            continue
        model = HistGradientBoostingRegressor(**_params(REGRESSOR_PARAMS, seed))
        model.fit(matrix[mask], y[mask])
        models[market] = model
    return EdgeFit(
        models=models,
        feature_names=names,
        features_actually_fit=kept,
        features_dropped_all_missing_in_train=dropped,
        seed=seed,
    )


def predict_market(fit: EdgeFit, frame: pd.DataFrame, market: str) -> np.ndarray:
    """Predict one sum market. A missing model returns NaN for every row."""
    assert_line_free_features(fit.features_actually_fit)
    if market not in fit.models or fit.models[market] is None or frame.empty:
        return np.full(len(frame), np.nan, dtype=np.float64)
    full = numeric_matrix(frame, fit.feature_names)
    matrix = _take_columns(full, fit.feature_names, fit.features_actually_fit)
    predicted = fit.models[market].predict(matrix)  # type: ignore[union-attr]
    return np.asarray(predicted, dtype=np.float64)


def _column_or_nan(frame: pd.DataFrame, name: str) -> np.ndarray:
    if name not in frame.columns:
        return np.full(len(frame), np.nan, dtype=np.float64)
    return _numeric_array(frame[name])


def _last10_values(frame: pd.DataFrame, market: str) -> np.ndarray:
    """Raw last-10 mean for each row.

    Combo markets add the component ``<stat>_last_10`` columns. A missing
    last-10 stays NaN. Last-5 is not used, and a missing window is not
    filled with 0.
    """
    total = np.zeros(len(frame), dtype=np.float64)
    present = np.ones(len(frame), dtype=bool)
    for stat in NAIVE_COMPONENTS[market]:
        values = _column_or_nan(frame, f"{stat}_last_10")
        finite = np.isfinite(values)
        present &= finite
        total = np.where(finite, total + values, total)
    total[~present] = np.nan
    return total


def _quotes_from_cell(cell: object) -> list[dict[str, object]] | None:
    """Parse one quote cell. None means the row has no quote payload.

    A list is checked before a null test. A null test on a list does not
    return one boolean. A blank string is no payload. The caller skips a
    missing payload. It does not use the stored American price.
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
            raise EdgeStudyError("a prop book quote cell is not JSON") from exc
    elif isinstance(cell, list):
        parsed = cell
    else:
        try:
            if pd.isna(cell):
                return None
        except (TypeError, ValueError):
            pass
        raise EdgeStudyError("a prop book quote cell is not a list")
    if not isinstance(parsed, list):
        raise EdgeStudyError("a prop book quote cell is not a list")
    books: list[dict[str, object]] = []
    for item in parsed:
        if not isinstance(item, dict):
            raise EdgeStudyError("a prop book quote is not an object")
        books.append(item)
    return books


def _prices_for_market(
    frame: pd.DataFrame,
    market: str,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Line and prices for scoring. A pick uses books that posted the line.

    A missing quote column, a null cell, or a blank cell is an unposted
    skip. The stored American price is not used. A quote on a different
    line is the same skip. The multi-season scorer uses this parser.
    """
    lines = _column_or_nan(frame, prop_line_column(market)).copy()
    overs = _column_or_nan(frame, prop_over_odds_column(market)).copy()
    unders = _column_or_nan(frame, prop_under_odds_column(market)).copy()
    flags = np.zeros(len(frame), dtype=np.int8)
    name = prop_book_quotes_column(market)
    if name not in frame.columns:
        flags[:] = 1
        lines[:] = np.nan
        overs[:] = np.nan
        unders[:] = np.nan
        return lines, overs, unders, flags
    for index, cell in enumerate(frame[name].tolist()):
        books = _quotes_from_cell(cell)
        if books is None:
            flags[index] = 1
            lines[index] = np.nan
            overs[index] = np.nan
            unders[index] = np.nan
            continue
        line = float(lines[index])
        if not math.isfinite(line):
            continue
        over, under, posted = prices_at_posted_line(books, line)
        if not posted:
            flags[index] = 1
            lines[index] = np.nan
            overs[index] = np.nan
            unders[index] = np.nan
            continue
        overs[index] = np.nan if over is None else over
        unders[index] = np.nan if under is None else under
    return lines, overs, unders, flags


def prediction_table(frame: pd.DataFrame, market: str, predicted: np.ndarray) -> pd.DataFrame:
    """Build the column contract :func:`evaluate_edge_picks` requires.

    ``last10`` is the raw last-10 mean, not the last-5 fallback. It is not
    a feature. MAE uses it only on rows that also have a finite line.
    ``unposted_line_skip`` is 1 when the bet line was a median no book
    posted. The caller sums it and drops it before scoring.
    """
    if len(predicted) != len(frame):
        raise EdgeStudyError("predictions do not align with the rows")
    lines, overs, unders, flags = _prices_for_market(frame, market)
    return pd.DataFrame(
        {
            "game_date": [as_date(value).isoformat() for value in frame["date"].tolist()],
            "prediction": np.asarray(predicted, dtype=np.float64),
            "line": lines,
            "actual": label_column(frame, market),
            "over_price": overs,
            "under_price": unders,
            "last10": _last10_values(frame, market),
            "unposted_line_skip": flags,
        }
    )


def split_training_dates(dates: Sequence[date]) -> tuple[tuple[date, ...], tuple[date, ...]]:
    """Split unique dates into an early fit part and a later margin part.

    The early part is about 80 percent of the dates (``floor``). The later
    part is the rest, about 20 percent. One date cannot be split, so it
    stays in the fit part and the margin part is empty. Two or more dates
    always leave at least one date for the margin. The caller must not
    pass a test date.

    Returns:
        ``(fit_dates, margin_dates)`` in calendar order.
    """
    unique = tuple(sorted(set(dates)))
    count = len(unique)
    if count < 2:
        return unique, ()
    fit_count = int(count * 0.8)
    if fit_count < 1:
        fit_count = 1
    if fit_count >= count:
        fit_count = count - 1
    return unique[:fit_count], unique[fit_count:]


def training_residual_sd(actual: np.ndarray, predicted: np.ndarray) -> float | None:
    """Sample SD of ``actual - prediction`` on the rows used to fit.

    Fewer than two finite residuals, or a zero SD, returns None. The
    margin grid is then the single value ``0``.
    """
    actual_values = np.asarray(actual, dtype=np.float64)
    predicted_values = np.asarray(predicted, dtype=np.float64)
    mask = np.isfinite(actual_values) & np.isfinite(predicted_values)
    if int(mask.sum()) < 2:
        return None
    sd = float(np.std(actual_values[mask] - predicted_values[mask], ddof=1))
    if not math.isfinite(sd) or sd <= 0.0:
        return None
    return sd


def scaled_margin_grid(residual_sd: float | None) -> tuple[float, ...]:
    """Return ``0``, ``0.5 sd``, and ``1 sd``, or ``(0,)`` when ``sd`` is missing."""
    if residual_sd is None:
        return (0.0,)
    return tuple(multiple * float(residual_sd) for multiple in MARGIN_MULTIPLES)


def margin_hit_grid_edge(margin: float, grid: Sequence[float], *, scaled: bool) -> bool:
    """True when a scaled choice lands on the low or high end of its grid."""
    if not scaled or not grid:
        return False
    low = min(float(value) for value in grid)
    high = max(float(value) for value in grid)
    return math.isclose(margin, low, rel_tol=0.0, abs_tol=1e-9) or math.isclose(
        margin, high, rel_tol=0.0, abs_tol=1e-9
    )


def _rows_on_dates(frame: pd.DataFrame, dates: Sequence[date]) -> pd.DataFrame:
    wanted = set(dates)
    if frame.empty or not wanted:
        return frame.iloc[0:0].reset_index(drop=True)
    mask = [as_date(value) in wanted for value in frame["date"].tolist()]
    return frame.loc[mask].reset_index(drop=True)


def _drop_skip_column(table: pd.DataFrame) -> pd.DataFrame:
    return table.drop(columns=["unposted_line_skip"], errors="ignore")


def _skip_count(table: pd.DataFrame) -> int:
    if "unposted_line_skip" not in table.columns or table.empty:
        return 0
    return int(table["unposted_line_skip"].sum())


def choose_scaled_margin(
    early_fit: EdgeFit | None,
    early: pd.DataFrame,
    held_out: pd.DataFrame,
    market: str,
) -> dict[str, Any]:
    """Choose one market's margin on held-out dates, in that market's units.

    ``early_fit`` was fit on ``early`` only. Residual SD is
    ``actual - prediction`` on those same early rows. The grid is 0, half
    that SD, and one SD. :func:`choose_margin` then runs on ``held_out``
    and nowhere else.

    An empty held-out frame does not call :func:`choose_margin`. The
    margin stays 0, ``margin_chosen`` is false, and ``hit_grid_edge`` is
    false because no grid point was scored. A missing or zero residual SD
    still calls :func:`choose_margin` on the single-point grid ``(0,)``.

    A test date must not be in ``early`` or ``held_out``. The caller refits
    on the full training window after this returns.
    """
    residual_sd: float | None = None
    if early_fit is not None and not early.empty:
        early_prediction = predict_market(early_fit, early, market)
        residual_sd = training_residual_sd(label_column(early, market), early_prediction)
    scaled = residual_sd is not None
    grid = scaled_margin_grid(residual_sd)
    selection = [as_date(value).isoformat() for value in held_out["date"].tolist()] if not held_out.empty else []
    if early_fit is None or held_out.empty:
        return {
            "margin": 0.0,
            "residual_sd": residual_sd,
            "grid": list(grid),
            "hit_grid_edge": False,
            "margin_chosen": False,
            "scaled": scaled,
            "used_fallback": True,
            "selection_dates": sorted(set(selection)),
        }
    held_prediction = predict_market(early_fit, held_out, market)
    held_table = _drop_skip_column(prediction_table(held_out, market, held_prediction))
    choice = choose_margin(held_table, grid=grid)
    margin = float(choice["margin"])
    return {
        "margin": margin,
        "residual_sd": residual_sd,
        "grid": list(grid),
        "hit_grid_edge": margin_hit_grid_edge(margin, grid, scaled=scaled),
        "margin_chosen": not bool(choice["used_fallback"]),
        "scaled": scaled,
        "used_fallback": bool(choice["used_fallback"]),
        "selection_dates": sorted(set(selection)),
    }


def _coverage_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Drop the missing-report flag so it cannot count as coverage by itself."""
    return frame.drop(columns=["injury_report_missing"], errors="ignore")


def injury_coverage(frame: pd.DataFrame) -> dict[str, Any]:
    """Count stored injury values. A zero counts. The flag alone does not.

    :func:`official_coverage_count` treats a non-null minute, count, or
    status as present, including a stored zero. ``injury_report_missing``
    is removed first, because a 1 there means the report was absent.
    ``player_injury_p_out`` of 0 (Available) is present too. The counts
    are coverage, not an effect.
    """
    rows = int(len(frame))
    covered = official_coverage_count(_coverage_frame(frame))
    if rows == 0:
        share = None
        p_share = None
        p_rows = 0
    else:
        p_out = _p_out_column(frame)
        p_rows = int(np.isfinite(p_out).sum())
        share = covered / rows
        p_share = p_rows / rows
    return {
        "row_count": rows,
        "rows_with_any_injury_value": covered,
        "any_injury_value_share": share,
        "rows_with_recorded_injury_value": covered,
        "recorded_injury_value_share": share,
        "zero_counts_as_coverage": True,
        "missing_report_flag_counts_as_coverage": False,
        "rows_with_player_p_out": p_rows,
        "player_p_out_share": p_share,
        "claim_injury_effect": False,
        "note": INJURY_NOTE,
    }


def _usable(frame: pd.DataFrame) -> pd.DataFrame:
    """Regular-season pregame rows from 2024 and 2025, except Cup finals.

    The championship dates are the same constant the multi-season split
    uses. 2024-12-17 and 2025-12-16 would otherwise enter this study.
    2023-12-09 is already outside the two seasons.
    """
    from app.ml.multiseason import NBA_CUP_CHAMPIONSHIP_DATES

    seasons = pd.to_numeric(frame["season"], errors="coerce")
    championship = [
        as_date(value) in NBA_CUP_CHAMPIONSHIP_DATES for value in frame["date"].tolist()
    ]
    mask = (
        (frame["info_source"].astype(str) == "pregame")
        & (frame["season_type"].astype(str) == "regular_season")
        & seasons.isin([2024, 2025])
        & ~pd.Series(championship, index=frame.index)
    )
    return frame.loc[mask].reset_index(drop=True)


def _fit_public(fit: EdgeFit) -> dict[str, Any]:
    return {
        "feature_names": list(fit.feature_names),
        "features_actually_fit": list(fit.features_actually_fit),
        "features_dropped_all_missing_in_train": list(fit.features_dropped_all_missing_in_train),
        "seed": fit.seed,
        "target": "actual stat, y_<market>",
        "line_in_features": False,
    }


def _score_public(result: dict[str, Any]) -> dict[str, Any]:
    """Drop nothing secret; the evaluator result is already aggregates plus the choice."""
    model = result["model"]
    return {
        "margin": result["margin"],
        "margin_choice": result["margin_choice"],
        "model": model,
        "grid_on_test": [
            {
                "margin": item["margin"],
                "hit_rate": item["hit_rate"],
                "roi": item["roi"],
                "hit_rate_ci_low": item["hit_rate_ci_low"],
                "hit_rate_ci_high": item["hit_rate_ci_high"],
                "roi_ci_low": item["roi_ci_low"],
                "roi_ci_high": item["roi_ci_high"],
                "n_picks": item["n_picks"],
                "n_dates": item["n_dates"],
                "n_priced": item["n_priced"],
                "eligible": item["eligible"],
            }
            for item in result["grid_on_test"]
        ],
        "always_over": result["always_over"],
        "always_under": result["always_under"],
        "correlation_prediction_vs_line": result["correlation_prediction_vs_line"],
        "mae_prediction": result["mae_prediction"],
        "mae_line": result["mae_line"],
        "mae_last10": result["mae_last10"],
        "mae_rows": result["mae_rows"],
        "test_rows": result["test_rows"],
    }


def _binary_stub(market: str, recorded_at: str) -> dict[str, Any]:
    return {
        "market": market,
        "ticket_id": "SPO-164",
        "eligible": False,
        "hit_rate": None,
        "roi": None,
        "hit_rate_ci_low": None,
        "hit_rate_ci_high": None,
        "ci_low": None,
        "ci_high": None,
        "roi_ci_low": None,
        "roi_ci_high": None,
        "n_dates": 0,
        "n_picks": 0,
        "recorded_at": recorded_at,
        "margin": None,
        "margin_hit_grid_edge": None,
        "unposted_line_skips": 0,
        "reason": "no two-sided over/under line; not a residual and not a pick market",
        "hit_rate_p_value": None,
        "roi_p_value": None,
    }


def _window_mask(frame: pd.DataFrame, windows: Sequence[DateWindow]) -> np.ndarray:
    return np.array([date_in_windows(as_date(value), windows) for value in frame["date"].tolist()], dtype=bool)


def run_edge_study(
    frame: pd.DataFrame,
    *,
    cutoff: date,
    windows: Sequence[DateWindow],
    draws: int = DEFAULT_DRAWS,
    seed: int = DEFAULT_SEED,
    synthetic: bool,
    recorded_at: str | None = None,
    command: str | None = None,
    code_version: str | None = None,
) -> dict[str, Any]:
    """Fit both regimes and score bets. Does not open a database.

    ``synthetic`` has no default. The caller says whether the rows are a
    made-up fixture. Omitting it cannot label a fixture as a database run.

    Eligibility uses regime (b), the pooled walk-forward weeks inside the
    real-opener window. Regime (a)'s real-opener block is reported and does
    not set ``eligible``.
    """
    if draws < 1:
        raise EdgeStudyError("bootstrap draws must be >= 1")
    if not windows:
        raise EdgeStudyError("real-opener window is empty")
    stamp = recorded_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    try:
        assert_nba_league(frame, role="input")
        assert_no_future_season(frame, role="input")
        split = split_two_seasons(frame, cutoff)
    except (EdgeStudyError, BaselineError, AblationError, RetrainError) as exc:
        raise EdgeStudyError(str(exc)) from exc

    regime_a_fit = fit_edge_models(split.train, seed)
    regime_a_dates = [as_date(value) for value in split.train["date"].tolist()]
    regime_a_fit_dates, regime_a_margin_dates = split_training_dates(regime_a_dates)
    regime_a_early = _rows_on_dates(split.train, regime_a_fit_dates)
    regime_a_held = _rows_on_dates(split.train, regime_a_margin_dates)
    regime_a_early_fit = fit_edge_models(regime_a_early, seed) if len(regime_a_early) else None
    regime_a: dict[str, Any] = {
        "name": "spo162_split",
        "fit": _fit_public(regime_a_fit),
        "injury_coverage_train": injury_coverage(split.train),
        "train_rows": int(len(split.train)),
        "validation_rows": int(len(split.validation)),
        "margin_fit_dates": [day.isoformat() for day in regime_a_fit_dates],
        "margin_held_out_dates": [day.isoformat() for day in regime_a_margin_dates],
        "markets": {},
    }
    for market in SUM_MARKETS:
        detail = choose_scaled_margin(regime_a_early_fit, regime_a_early, regime_a_held, market)
        valid_table = prediction_table(
            split.validation,
            market,
            predict_market(regime_a_fit, split.validation, market),
        )
        full = evaluate_edge_picks(
            _drop_skip_column(valid_table),
            margin=detail["margin"],
            margin_grid=tuple(detail["grid"]),
            draws=draws,
            seed=seed,
            market=market,
            recorded_at=stamp,
        )
        in_window = _window_mask(split.validation, windows)
        subset = valid_table.iloc[np.flatnonzero(in_window)].reset_index(drop=True)
        opener = evaluate_edge_picks(
            _drop_skip_column(subset),
            margin=detail["margin"],
            margin_grid=tuple(detail["grid"]),
            draws=draws,
            seed=seed,
            market=market,
            recorded_at=stamp,
        )
        scored = _score_public(full)
        scored["margin_detail"] = detail
        scored["unposted_line_skips"] = _skip_count(valid_table)
        opener_scored = _score_public(opener)
        opener_scored["margin_detail"] = detail
        opener_scored["unposted_line_skips"] = _skip_count(subset)
        regime_a["markets"][market] = {
            "validation_with_line": scored,
            "real_opener_subset": opener_scored,
        }

    usable = _usable(frame)
    parts: dict[str, list[pd.DataFrame]] = {market: [] for market in SUM_MARKETS}
    test_tables: dict[str, list[pd.DataFrame]] = {market: [] for market in SUM_MARKETS}
    folds: list[dict[str, Any]] = []
    last_fit: EdgeFit | None = None
    for window in windows:
        blocks = calendar_weeks(window.start, window.end)
        for test_start, test_end in blocks[1:]:
            dates = [as_date(value) for value in usable["date"].tolist()]
            train_mask, test_mask = training_and_test_masks(dates, test_start, test_end)
            if not bool(train_mask.any()) or not bool(test_mask.any()):
                continue
            train = usable.iloc[np.flatnonzero(train_mask)].reset_index(drop=True)
            test = usable.iloc[np.flatnonzero(test_mask)].reset_index(drop=True)
            train_dates = [as_date(value) for value in train["date"].tolist()]
            fit_dates, margin_dates = split_training_dates(train_dates)
            early = _rows_on_dates(train, fit_dates)
            held_out = _rows_on_dates(train, margin_dates)
            held_out = held_out.iloc[np.flatnonzero(_window_mask(held_out, windows))].reset_index(drop=True) if len(held_out) else held_out
            early_fit = fit_edge_models(early, seed) if len(early) else None
            fit = fit_edge_models(train, seed)
            last_fit = fit
            fold_margins: dict[str, float] = {}
            fold_details: dict[str, dict[str, Any]] = {}
            for market in SUM_MARKETS:
                detail = choose_scaled_margin(early_fit, early, held_out, market)
                test_table = prediction_table(test, market, predict_market(fit, test, market))
                parts[market].append(assign_picks(_drop_skip_column(test_table), detail["margin"]))
                test_tables[market].append(test_table)
                fold_margins[market] = float(detail["margin"])
                fold_details[market] = detail
            test_dates = [as_date(value) for value in test["date"].tolist()]
            folds.append(
                {
                    "test_start": test_start.isoformat(),
                    "test_end": test_end.isoformat(),
                    "train_rows": int(len(train)),
                    "test_rows": int(len(test)),
                    "train_max_date": max(train_dates).isoformat(),
                    "test_min_date": min(test_dates).isoformat(),
                    "margin_fit_dates": [day.isoformat() for day in fit_dates],
                    "margin_held_out_dates": [day.isoformat() for day in margin_dates],
                    "margin_by_market": fold_margins,
                    "margin_detail_by_market": fold_details,
                }
            )

    regime_b_markets: dict[str, Any] = {}
    summaries: dict[str, dict[str, Any]] = {}
    for market in SUM_MARKETS:
        if parts[market]:
            pooled = pd.concat(parts[market], ignore_index=True)
            tables = pd.concat(test_tables[market], ignore_index=True)
        else:
            empty = pd.DataFrame(
                {
                    "game_date": pd.Series(dtype="object"),
                    "prediction": pd.Series(dtype="float64"),
                    "line": pd.Series(dtype="float64"),
                    "actual": pd.Series(dtype="float64"),
                    "over_price": pd.Series(dtype="float64"),
                    "under_price": pd.Series(dtype="float64"),
                }
            )
            pooled = assign_picks(empty)
            tables = pooled
        summary = summarize_picks(pooled, draws=draws, seed=seed)
        summaries[market] = summary
        baselines_over = summarize_picks(assign_picks(tables, force_side="over"), draws=draws, seed=seed) if len(tables) else summary
        baselines_under = summarize_picks(assign_picks(tables, force_side="under"), draws=draws, seed=seed) if len(tables) else summary
        prediction = tables["prediction"].to_numpy(dtype=np.float64) if "prediction" in tables.columns else np.zeros(0)
        line = tables["line"].to_numpy(dtype=np.float64) if "line" in tables.columns else np.zeros(0)
        actual = tables["actual"].to_numpy(dtype=np.float64) if "actual" in tables.columns else np.zeros(0)
        last10 = tables["last10"].to_numpy(dtype=np.float64) if "last10" in tables.columns else None
        errors = comparison_mae(actual, prediction, line, last10)
        regime_b_markets[market] = {
            "model": summary,
            "always_over": baselines_over,
            "always_under": baselines_under,
            "correlation_prediction_vs_line": _corr(prediction, line),
            "mae_prediction": errors["mae_prediction"],
            "mae_line": errors["mae_line"],
            "mae_last10": errors["mae_last10"],
            "mae_rows": errors["mae_rows"],
            "test_rows": int(len(tables)),
            "unposted_line_skips": _skip_count(tables),
        }

    hit_p = [summaries[market]["hit_rate_p_value"] for market in SUM_MARKETS]
    roi_p = [summaries[market]["roi_p_value"] for market in SUM_MARKETS]
    hit_holm = holm_adjust(hit_p)
    roi_holm = holm_adjust(roi_p)
    candidates: list[dict[str, Any]] = []
    for index, market in enumerate(SUM_MARKETS):
        summary = summaries[market]
        used = [float(fold["margin_by_market"][market]) for fold in folds]
        edges = [bool(fold["margin_detail_by_market"][market]["hit_grid_edge"]) for fold in folds]
        if not used:
            margin_value: float | list[float] | None = None
            edge_value: bool | list[bool] | None = None
        elif all(item == used[0] for item in used):
            margin_value = used[0]
            edge_value = edges[0] if all(item == edges[0] for item in edges) else edges
        else:
            margin_value = used
            edge_value = edges[0] if all(item == edges[0] for item in edges) else edges
        if summary["n_picks"] == 0:
            reason = "no non-push picks on the walk-forward"
        elif summary["eligible"]:
            reason = None
        else:
            reason = "failed the pre-registered walk-forward gate"
        record = {
            "market": market,
            "ticket_id": "SPO-164",
            "eligible": bool(summary["eligible"]),
            "hit_rate": summary["hit_rate"],
            "roi": summary["roi"],
            "hit_rate_ci_low": summary["hit_rate_ci_low"],
            "hit_rate_ci_high": summary["hit_rate_ci_high"],
            "ci_low": summary["hit_rate_ci_low"],
            "ci_high": summary["hit_rate_ci_high"],
            "roi_ci_low": summary["roi_ci_low"],
            "roi_ci_high": summary["roi_ci_high"],
            "n_dates": summary["n_dates"],
            "n_picks": summary["n_picks"],
            "recorded_at": stamp,
            "margin": margin_value,
            "margin_hit_grid_edge": edge_value,
            "unposted_line_skips": regime_b_markets[market]["unposted_line_skips"],
            "hit_rate_p_value": summary["hit_rate_p_value"],
            "roi_p_value": summary["roi_p_value"],
            "holm_hit_rate_p": hit_holm[index],
            "holm_roi_p": roi_holm[index],
            "reason": reason,
        }
        candidates.append(record)
        regime_b_markets[market]["candidate"] = record
    for market in BINARY_MARKETS:
        candidates.append(_binary_stub(market, stamp))

    return {
        "ticket": "SPO-164",
        "method": "edge vs line",
        "synthetic": bool(synthetic),
        "data_label": (
            "synthetic fixture, not real players"
            if synthetic
            else "not labeled synthetic"
        ),
        "design_change": (
            "The original plan regressed actual - line. The target is now the "
            "actual stat from box-score and injury features. The line is used "
            "only as edge = prediction - line at selection and scoring."
        ),
        "question": (
            "Does a stat prediction that never sees the line beat that line "
            "as an over/under bet on the real-opener window?"
        ),
        "ran_against_database": not bool(synthetic),
        "real_database_metrics": "PENDING" if synthetic else "scored from the input dataset",
        "multi_season": False,
        "seasons_trained": [2024, 2025],
        "production_flags_changed": False,
        "library": "scikit-learn",
        "library_version": sklearn.__version__,
        "python_version": sys.version.split()[0],
        "seed": seed,
        "bootstrap_draws": draws,
        "bootstrap_cluster": "game date",
        "break_even_hit_rate": BREAKEVEN_HIT_RATE,
        "margin_grid": list(MARGIN_MULTIPLES),
        "margin_grid_units": "multiples of the training-set residual SD, chosen per market",
        "cutoff": cutoff.isoformat(),
        "real_opener_windows": [
            {"start": window.start.isoformat(), "end": window.end.isoformat()} for window in windows
        ],
        "code_version": resolve_code_version(code_version),
        "command": command,
        "recorded_at": stamp,
        "eligibility_rule": (
            "hit_rate_ci_low > 0.524 AND roi_ci_low > 0 AND n_dates >= 30 "
            "AND n_picks >= 200 on the walk-forward real-opener pool"
        ),
        "primary_regime": "real_opener_walk_forward",
        "regime_spo162_split": regime_a,
        "regime_real_opener_walk_forward": {
            "fit": _fit_public(last_fit) if last_fit is not None else None,
            "folds": folds,
            "markets": regime_b_markets,
            "injury_coverage_note": INJURY_NOTE,
        },
        "eligibility_candidates": candidates,
    }


def _corr(left: np.ndarray, right: np.ndarray) -> float | None:
    mask = np.isfinite(left) & np.isfinite(right)
    if int(mask.sum()) < 2:
        return None
    if float(np.std(left[mask])) == 0.0 or float(np.std(right[mask])) == 0.0:
        return None
    value = float(np.corrcoef(left[mask], right[mask])[0, 1])
    if not math.isfinite(value):
        return None
    return value


def _json_ready(value: object) -> object:
    if isinstance(value, dict):
        return {str(key): _json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    if isinstance(value, (np.floating, float)):
        number = float(value)
        if math.isnan(number) or math.isinf(number):
            return None
        return number
    if isinstance(value, (np.integer, int)) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, (np.bool_, bool)):
        return bool(value)
    if value is None or isinstance(value, str):
        return value
    return str(value)


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_json_ready(payload), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def eligibility_document(result: dict[str, Any]) -> dict[str, Any]:
    """Candidate records only. This is not ``data/model_eligibility.json``."""
    return {
        "ticket_id": "SPO-164",
        "recorded_at": result["recorded_at"],
        "synthetic": result["synthetic"],
        "data_label": result["data_label"],
        "primary_regime": result["primary_regime"],
        "rule": result["eligibility_rule"],
        "markets": result["eligibility_candidates"],
    }


def _fmt(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value)


def render_report(result: dict[str, Any]) -> str:
    """Plain-language aggregate report. No player rows."""
    lines = [
        "# SPO-164 edge versus the line",
        "",
    ]
    if result["synthetic"]:
        lines.extend(
            [
                "SYNTHETIC FIXTURE. These rows are made up. They are not real players and not a betting result.",
                "",
            ]
        )
    lines.extend(
        [
            result["design_change"],
            "",
            f"Break-even hit rate is {result['break_even_hit_rate']} (52.4% at -110).",
            f"Bootstrap draws {result['bootstrap_draws']}, seed {result['seed']}, clustered by game date.",
            f"Eligibility uses {result['primary_regime']}.",
            f"Rule: {result['eligibility_rule']}.",
            "",
            "## Injury coverage",
            "",
            result["regime_spo162_split"]["injury_coverage_train"]["note"],
            (
                "Training rows with a stored injury value: "
                f"{result['regime_spo162_split']['injury_coverage_train']['rows_with_any_injury_value']} "
                f"of {result['regime_spo162_split']['injury_coverage_train']['row_count']}. "
                "A stored zero counts. A missing-report flag alone does not."
            ),
            (
                "Training rows with player_injury_p_out: "
                f"{result['regime_spo162_split']['injury_coverage_train']['rows_with_player_p_out']}."
            ),
            "No injury effect is claimed.",
            "",
            "## Walk-forward (this sets eligible)",
            "",
        ]
    )
    folds = result["regime_real_opener_walk_forward"]["folds"]
    lines.append(f"Test weeks scored: {len(folds)}.")
    lines.append(
        "Each market's margin is 0, 0.5, or 1 times that market's training residual SD, "
        "chosen on the later training dates only. A test date is not used. "
        "A value on either end of that grid is marked."
    )
    for market, block in result["regime_real_opener_walk_forward"]["markets"].items():
        model = block["model"]
        lines.append(
            f"{market}: margin {_fmt(block['candidate']['margin'])}, "
            f"grid edge {block['candidate']['margin_hit_grid_edge']}, "
            f"unposted-line skips {block['unposted_line_skips']}, "
            f"hit rate {_fmt(model['hit_rate'])} "
            f"[{_fmt(model['hit_rate_ci_low'])}, {_fmt(model['hit_rate_ci_high'])}], "
            f"ROI {_fmt(model['roi'])} "
            f"[{_fmt(model['roi_ci_low'])}, {_fmt(model['roi_ci_high'])}], "
            f"picks {model['n_picks']}, dates {model['n_dates']}, "
            f"eligible {model['eligible']}. "
            f"Always-over hit rate {_fmt(block['always_over']['hit_rate'])}. "
            f"Always-under hit rate {_fmt(block['always_under']['hit_rate'])}. "
            f"Corr(prediction, line) {_fmt(block['correlation_prediction_vs_line'])}."
        )
    lines.extend(["", "## SPO-162 split, real-opener subset (reported, not the eligible flag)", ""])
    for market, block in result["regime_spo162_split"]["markets"].items():
        model = block["real_opener_subset"]["model"]
        lines.append(
            f"{market}: margin {block['real_opener_subset']['margin']}, "
            f"hit rate {_fmt(model['hit_rate'])}, ROI {_fmt(model['roi'])}, "
            f"picks {model['n_picks']}, dates {model['n_dates']}, "
            f"corr {_fmt(block['real_opener_subset']['correlation_prediction_vs_line'])}."
        )
    if result["synthetic"]:
        footer = "Real-database numbers are not in this run."
    else:
        footer = "These numbers come from the input dataset. This run is not marked synthetic."
    lines.extend(["", footer, ""])
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.ml.edge_vs_line",
        description="Score a line-free stat model by over/under edge. Does not open a database.",
    )
    parser.add_argument("--dataset", required=True, type=Path)
    parser.add_argument("--cutoff", default="2026-01-15")
    parser.add_argument("--real-opener-window", default="2026-01-27:2026-03-22")
    parser.add_argument("--bootstrap-draws", type=int, default=DEFAULT_DRAWS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--eligibility-out", required=True, type=Path)
    origin = parser.add_mutually_exclusive_group(required=True)
    origin.add_argument(
        "--synthetic",
        action="store_true",
        help="Label every output as a made-up fixture.",
    )
    origin.add_argument(
        "--from-database",
        action="store_true",
        help="The rows came from a database export. This command still does not open a database.",
    )
    parser.add_argument("--code-version", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry. Returns 0 on success and 1 on a data error."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cutoff = date.fromisoformat(args.cutoff)
        windows = parse_real_opener_windows(args.real_opener_window)
        frame = load_dataset(args.dataset)
        result = run_edge_study(
            frame,
            cutoff=cutoff,
            windows=windows,
            draws=args.bootstrap_draws,
            seed=args.seed,
            synthetic=args.synthetic,
            command="python -m app.ml.edge_vs_line " + shlex.join(argv if argv is not None else sys.argv[1:]),
            code_version=args.code_version,
        )
        write_json(args.out, result)
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(render_report(result), encoding="utf-8")
        write_json(args.eligibility_out, eligibility_document(result))
    except (OSError, ValueError) as exc:
        print(str(exc).split("://", maxsplit=1)[0], file=sys.stderr)
        return 1
    eligible = [row["market"] for row in result["eligibility_candidates"] if row["eligible"]]
    label = "synthetic" if result["synthetic"] else "unlabeled"
    print(
        f"{label} edge study wrote {args.out.name}. "
        f"Eligible markets: {eligible or 'none'}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
