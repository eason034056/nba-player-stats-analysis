"""Ablation: do placeholder-era tip-stamped game-odds openers help?

Three arms, one shared row set:

- ``strict`` — the pregame baseline fit on the export built with the flag off.
- ``flag_on`` — the same feature list fit on the export built with the flag on.
- ``naive_last10`` — no fit. Last-10 played mean, last-5 when last-10 is missing.

Train is 2024-25 regular-season pregame. Validation is 2025-26 regular-season
pregame. Season 2026-27 is excluded. Every measured arm is scored on the
validation rows where every catalog label is present and the naive exists
for every sum market.

Sum markets report MAE. Double-double and triple-double report Brier.
``flag_on - strict`` and ``flag_on - naive_last10`` are paired differences
of those per-row errors, with a date-cluster bootstrap 95% CI. A negative
number means ``flag_on`` has lower error. Clusters are the game date.
B defaults to 5000, the same draw count as the SPO-155 independent check.
The bootstrap lives here because ``ablation_injury.py`` does not define one.

The command does not open a database, does not write ``predictions``, and
does not turn the flag on. A lower error can be leakage. See
``docs/decisions/SPO-161/leakage_risk.md``.

Run from ``backend/``::

    DATABASE_URL="" python -m app.ml.ablation_openers \\
        --strict-dataset <strict.parquet> \\
        --flag-on-dataset <flag-on.parquet> \\
        --out <ablation.json> \\
        --report <ablation.md>
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from app.ml.ablation_injury import (
    AblationError,
    _naive_ready,
    _require_unique,
    assert_frame_allowed,
    assert_same_scored_rows,
    fit_arm,
    numeric_matrix,
    row_keys,
    score_fitted_arm,
    score_naive_arm,
)
from app.ml.baseline import (
    BINARY_MARKETS,
    EXCLUDED_SEASON,
    SEED,
    SUM_MARKETS,
    BaselineError,
    headline_feature_names,
    index_prop_lines,
    label_column,
    naive_column,
    positive_rate,
    split_dataset,
)
from app.ml.game_odds import ODDS_COLUMNS, ODDS_VALUE_COLUMNS
from app.ml.labels import label_column_names
from app.ml.placeholder_openers import DEFAULT_PLACEHOLDER_ERA_BEFORE, PLACEHOLDER_ERA_EVIDENCE
from app.ml.train_baseline import (
    _predict_probability,
    _predict_regression,
    _take_columns,
    load_dataset,
    load_prop_lines,
    write_metrics,
)

logger = logging.getLogger(__name__)

DEFAULT_BOOTSTRAP_DRAWS = 5000
_FEATURES = headline_feature_names()

DOCUMENTED_COMMAND = (
    'DATABASE_URL="" python -m app.ml.ablation_openers '
    "--strict-dataset <strict.parquet> --flag-on-dataset <flag-on.parquet> "
    "--out <ablation.json> --report <ablation.md>"
)


class OpenerAblationError(ValueError):
    """The opener ablation inputs break a split, a row set, or the bootstrap."""


def _series_equal(left: pd.Series, right: pd.Series) -> bool:
    """True when two columns match, treating null as equal to null."""
    left_missing = left.isna().to_numpy()
    right_missing = right.isna().to_numpy()
    if left_missing.shape != right_missing.shape or not np.array_equal(left_missing, right_missing):
        return False
    kept = ~left_missing
    return left.to_numpy()[kept].tolist() == right.to_numpy()[kept].tolist()


def _require_columns(frame: pd.DataFrame, role: str) -> None:
    """Raise when a frame is missing a column the ablation reads.

    A missing name is ``OpenerAblationError``, not ``KeyError``.
    """
    needed = (
        "league",
        "season",
        "date",
        "bdl_game_id",
        "bdl_player_id",
        "info_source",
        "season_type",
        "as_of",
        *_FEATURES,
        *label_column_names(),
    )
    missing = [name for name in needed if name not in frame.columns]
    if missing:
        raise OpenerAblationError(f"{role} dataset is missing columns: " + ", ".join(missing))


def _sort_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Return ``frame`` ordered by league, season, game, and player."""
    keys = row_keys(frame)
    order = sorted(range(len(frame)), key=lambda index: keys[index])
    return frame.iloc[order].reset_index(drop=True)


def _assert_same_keys(strict: pd.DataFrame, flag_on: pd.DataFrame, role: str) -> None:
    try:
        assert_same_scored_rows(
            {"strict": row_keys(strict), "flag_on": row_keys(flag_on)}
        )
    except AblationError as exc:
        raise OpenerAblationError(f"{role}: {exc}") from exc


def _assert_shared_values(strict: pd.DataFrame, flag_on: pd.DataFrame, role: str) -> None:
    """Raise when the two exports differ outside the game-odds columns.

    Odds columns are the treatment. Every other column is the shared row.
    """
    odds = set(ODDS_COLUMNS)
    extra = [name for name in flag_on.columns if name not in strict.columns and name not in odds]
    if extra:
        raise OpenerAblationError(
            f"{role}: flag_on has columns the strict export does not: " + ", ".join(extra)
        )
    for name in strict.columns:
        if name in odds:
            continue
        if name not in flag_on.columns:
            raise OpenerAblationError(f"{role}: flag_on dataset is missing column {name}")
        if not _series_equal(strict[name], flag_on[name]):
            raise OpenerAblationError(
                f"{role}: strict and flag_on differ on {name}, so they are not one shared row set"
            )


def _cluster_label(value: object) -> str:
    """Return the calendar day used as a bootstrap cluster."""
    try:
        if pd.isna(value):
            raise OpenerAblationError("a scored row has no game date")
    except TypeError:
        pass
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    raise OpenerAblationError(f"game date {value!r} is not a calendar date")


def date_cluster_bootstrap_delta(
    dates: Sequence[object],
    left_error: np.ndarray,
    right_error: np.ndarray,
    *,
    draws: int = DEFAULT_BOOTSTRAP_DRAWS,
    seed: int,
) -> dict[str, object]:
    """Bootstrap ``mean(left_error - right_error)`` by resampling game dates.

    Rows that share a calendar date are one cluster. A draw resamples the
    clusters with replacement, keeps every row of a chosen cluster, and
    repeats a cluster that was chosen twice. The point is the full-sample
    mean, not the mean of the draws. The 95% interval is the 2.5 and 97.5
    percentiles of the draws (numpy ``linear``). ``seed`` fixes
    ``numpy.random.Generator``. B is ``draws`` (default 5000).

    A negative point means the left arm has lower error than the right arm.
    One cluster makes every draw the same sample, so the interval equals
    the point.

    Raises:
        OpenerAblationError: the arrays disagree, a date is missing, a
            value is not finite, or ``draws`` is below 1.
    """
    left = np.asarray(left_error, dtype=np.float64)
    right = np.asarray(right_error, dtype=np.float64)
    if left.ndim != 1 or left.shape != right.shape:
        raise OpenerAblationError("bootstrap errors must be two equal 1-d arrays")
    if left.size == 0:
        raise OpenerAblationError("bootstrap needs at least one scored row")
    if not np.isfinite(left).all() or not np.isfinite(right).all():
        raise OpenerAblationError("bootstrap errors must be finite")
    if draws < 1:
        raise OpenerAblationError("bootstrap draws must be >= 1")
    if len(dates) != int(left.size):
        raise OpenerAblationError("bootstrap dates must align with the errors")
    labels = [_cluster_label(value) for value in dates]
    order: list[str] = []
    groups: dict[str, list[int]] = {}
    for index, label in enumerate(labels):
        bucket = groups.get(label)
        if bucket is None:
            order.append(label)
            groups[label] = [index]
        else:
            bucket.append(index)
    clusters = [np.asarray(groups[label], dtype=np.int64) for label in order]
    cluster_count = len(clusters)
    rng = np.random.default_rng(seed)
    samples = np.empty(draws, dtype=np.float64)
    for draw in range(draws):
        chosen = rng.integers(0, cluster_count, size=cluster_count)
        idx = np.concatenate([clusters[int(item)] for item in chosen])
        samples[draw] = float(np.mean(left[idx] - right[idx]))
    point = float(np.mean(left - right))
    low, high = np.quantile(samples, [0.025, 0.975], method="linear")
    return {
        "point": point,
        "ci_low": float(low),
        "ci_high": float(high),
        "draws": int(draws),
        "seed": int(seed),
        "cluster": "game date",
        "cluster_count": cluster_count,
        "row_count": int(left.size),
        "percentile": "2.5 and 97.5, linear",
        "sign": "negative means the first arm has lower error",
    }


def rows_with_any_odds_value(frame: pd.DataFrame) -> int:
    """Count rows with any non-null opening spread, total, or implied points."""
    _require_odds_columns(frame, "frame")
    mask = np.zeros(len(frame), dtype=bool)
    for name in ODDS_VALUE_COLUMNS:
        mask |= ~frame[name].isna().to_numpy()
    return int(mask.sum())


def rows_gaining_game_odds_feature(strict: pd.DataFrame, flag_on: pd.DataFrame) -> int:
    """Count rows that gain a game-odds value under the flag.

    A row gains when any of ``ODDS_VALUE_COLUMNS`` is null on ``strict`` and
    not null on ``flag_on``. The two frames must already be aligned.

    Raises:
        OpenerAblationError: an odds column is missing, or the lengths differ.
    """
    _require_odds_columns(strict, "strict")
    _require_odds_columns(flag_on, "flag_on")
    if len(strict) != len(flag_on):
        raise OpenerAblationError("coverage frames have different lengths")
    gained = np.zeros(len(strict), dtype=bool)
    for name in ODDS_VALUE_COLUMNS:
        gained |= strict[name].isna().to_numpy() & ~flag_on[name].isna().to_numpy()
    return int(gained.sum())


def _require_odds_columns(frame: pd.DataFrame, role: str) -> None:
    missing = [name for name in ODDS_VALUE_COLUMNS if name not in frame.columns]
    if missing:
        raise OpenerAblationError(
            f"{role} dataset is missing game-odds columns: " + ", ".join(missing)
        )


def _excluded_count(frame: pd.DataFrame) -> int:
    seasons = pd.to_numeric(frame["season"], errors="coerce")
    if bool(seasons.isna().any()):
        raise OpenerAblationError("every row needs a season")
    return int((seasons.astype(int) >= EXCLUDED_SEASON).sum())


def _season_list(frame: pd.DataFrame) -> list[int]:
    if frame.empty:
        return []
    return sorted({int(value) for value in frame["season"].tolist()})


def _per_row_errors(
    frame: pd.DataFrame,
    fitted: object,
    train: pd.DataFrame,
) -> dict[str, np.ndarray]:
    """Absolute error per sum market, squared error per binary market."""
    names = _FEATURES
    full = numeric_matrix(frame, names)
    matrix = _take_columns(full, names, fitted.features_actually_fit)  # type: ignore[attr-defined]
    errors: dict[str, np.ndarray] = {}
    for market in SUM_MARKETS:
        y = label_column(frame, market)
        predicted = _predict_regression(fitted.models[market], matrix)  # type: ignore[attr-defined]
        errors[market] = np.abs(y - predicted)
    for market in BINARY_MARKETS:
        y = label_column(frame, market)
        probability = _predict_probability(fitted.models[market], matrix)  # type: ignore[attr-defined]
        errors[market] = (probability - y) ** 2
    return errors


def _naive_errors(frame: pd.DataFrame, train: pd.DataFrame) -> dict[str, np.ndarray]:
    """Per-row naive error. Binary markets use the training positive rate."""
    errors: dict[str, np.ndarray] = {}
    for market in SUM_MARKETS:
        y = label_column(frame, market)
        errors[market] = np.abs(y - naive_column(frame, market))
    for market in BINARY_MARKETS:
        y = label_column(frame, market)
        rate = positive_rate(label_column(train, market))
        if rate is None:
            raise OpenerAblationError(f"{market} has no training labels for the naive rate")
        errors[market] = (np.full(len(frame), rate, dtype=np.float64) - y) ** 2
    return errors


def _metric_value(block: Mapping[str, object], market: str) -> tuple[str, float]:
    if market in SUM_MARKETS:
        value = block.get("mae")
        if not isinstance(value, (int, float)):
            raise OpenerAblationError(f"{market} is missing MAE")
        return "mae", float(value)
    value = block.get("brier")
    if not isinstance(value, (int, float)):
        raise OpenerAblationError(f"{market} is missing Brier")
    return "brier", float(value)


def decide_openers(
    markets: Mapping[str, Mapping[str, object]],
) -> tuple[str, str, str]:
    """Choose the keep-off sentence from the flag_on-minus-strict intervals.

    The action is always ``keep_off``. The reading says why.

    - Any market whose 95% CI is entirely above 0: ``worse``.
    - Every market's CI entirely below 0: ``lower_error_on_every_market``.
      That reading still keeps the flag off, because the gain can be leakage.
    - Anything else, including a CI that touches 0: ``no_clean_gain``.

    The naive comparison is not an input. A tie is not a win.
    """
    worse: list[str] = []
    better: list[str] = []
    ordered = list(SUM_MARKETS) + list(BINARY_MARKETS)
    for market in ordered:
        block = markets[market]["flag_on_minus_strict"]
        if not isinstance(block, Mapping):
            raise OpenerAblationError(f"{market} is missing the strict comparison")
        low = block.get("ci_low")
        high = block.get("ci_high")
        if not isinstance(low, (int, float)) or not isinstance(high, (int, float)):
            raise OpenerAblationError(f"{market} is missing a bootstrap interval")
        if float(low) > 0.0:
            worse.append(market)
        elif float(high) < 0.0:
            better.append(market)
    if worse:
        text = (
            "keep-off: flag_on has higher error than strict on "
            + ", ".join(worse)
            + ". A positive delta means flag_on is worse. The flag stays off."
        )
        return "keep_off", "worse", text
    if len(better) == len(ordered):
        text = (
            "keep-off: flag_on has lower error than strict on every market, "
            "and each 95% CI is entirely below 0. A gain can be leakage from a "
            "line stamped at tip that was not known at tip minus 3 hours. "
            "Do not turn the flag on until a real-data timing check and an explicit OK. "
            "The flag stays off."
        )
        return "keep_off", "lower_error_on_every_market", text
    text = (
        "keep-off: flag_on does not have a lower error than strict on every market "
        "with a 95% CI entirely below 0. The flag stays off."
    )
    return "keep_off", "no_clean_gain", text


def _prepare(frame: pd.DataFrame, role: str) -> pd.DataFrame:
    _require_columns(frame, role)
    _require_unique(frame, role)
    return frame


def _run_openers(
    strict: pd.DataFrame,
    flag_on: pd.DataFrame,
    lines: Sequence[object],
    *,
    seed: int,
    draws: int,
    era_before: date,
    era_source: str,
) -> dict[str, object]:
    import sklearn

    strict = _prepare(strict, "strict")
    flag_on = _prepare(flag_on, "flag_on")
    if _excluded_count(strict) != _excluded_count(flag_on):
        raise OpenerAblationError("strict and flag_on do not exclude the same number of 2026-27 rows")
    excluded = _excluded_count(strict)
    strict_split = split_dataset(strict)
    flag_split = split_dataset(flag_on)
    if strict_split.train.empty:
        raise OpenerAblationError(
            "the training split has no rows. "
            "Train is season 2024 regular-season pregame. "
            "Season 2026-27 is excluded and is not a training set."
        )
    strict_train = _sort_frame(strict_split.train)
    flag_train = _sort_frame(flag_split.train)
    strict_valid = _sort_frame(strict_split.validation)
    flag_valid = _sort_frame(flag_split.validation)
    _assert_same_keys(strict_train, flag_train, "training")
    _assert_same_keys(strict_valid, flag_valid, "validation")
    _assert_shared_values(strict_train, flag_train, "training")
    _assert_shared_values(strict_valid, flag_valid, "validation")
    assert_frame_allowed(strict_train, role="training")
    assert_frame_allowed(strict_valid, role="selection")
    ready = _naive_ready(strict_valid)
    if not np.array_equal(ready, _naive_ready(flag_valid)):
        raise OpenerAblationError("naive readiness differs between strict and flag_on")
    if not bool(ready.any()):
        raise OpenerAblationError("no validation row has a naive projection and labels")
    strict_scored = _sort_frame(strict_valid.loc[ready].reset_index(drop=True))
    flag_scored = _sort_frame(flag_valid.loc[ready].reset_index(drop=True))
    _assert_same_keys(strict_scored, flag_scored, "scored rows")
    assert_frame_allowed(strict_scored, role="selection")
    train_seasons = _season_list(strict_train)
    scored_seasons = _season_list(strict_scored)
    used_later = any(season >= EXCLUDED_SEASON for season in train_seasons + scored_seasons)
    if used_later:
        raise OpenerAblationError("season 2026-27 was used for training or selection")
    if _excluded_count(strict_train) or _excluded_count(strict_scored):
        raise OpenerAblationError("season 2026-27 was used for training or selection")

    grouped = index_prop_lines(lines)  # type: ignore[arg-type]
    strict_fit = fit_arm(strict_train, _FEATURES, seed)
    flag_fit = fit_arm(flag_train, _FEATURES, seed)
    strict_markets = score_fitted_arm(
        strict_scored, strict_fit, _FEATURES, strict_train, grouped, "strict"
    )
    flag_markets = score_fitted_arm(
        flag_scored, flag_fit, _FEATURES, flag_train, grouped, "flag_on"
    )
    naive_markets = score_naive_arm(strict_scored, strict_train, grouped)
    assert_same_scored_rows(
        {
            "strict": row_keys(strict_scored),
            "flag_on": row_keys(flag_scored),
            "naive_last10": row_keys(strict_scored),
        }
    )

    dates = strict_scored["date"].tolist()
    strict_errors = _per_row_errors(strict_scored, strict_fit, strict_train)
    flag_errors = _per_row_errors(flag_scored, flag_fit, flag_train)
    naive_errors = _naive_errors(strict_scored, strict_train)
    markets: dict[str, dict[str, object]] = {}
    cluster_count: int | None = None
    for market in list(SUM_MARKETS) + list(BINARY_MARKETS):
        versus_strict = date_cluster_bootstrap_delta(
            dates, flag_errors[market], strict_errors[market], draws=draws, seed=seed
        )
        versus_naive = date_cluster_bootstrap_delta(
            dates, flag_errors[market], naive_errors[market], draws=draws, seed=seed
        )
        if cluster_count is None:
            cluster_count = int(versus_strict["cluster_count"])
        elif int(versus_strict["cluster_count"]) != cluster_count:
            raise OpenerAblationError("bootstrap cluster counts differ across markets")
        name, strict_value = _metric_value(strict_markets[market], market)
        _, flag_value = _metric_value(flag_markets[market], market)
        gap = flag_value - strict_value
        if abs(float(versus_strict["point"]) - gap) > 1e-6:
            raise OpenerAblationError(
                f"{market} bootstrap point {versus_strict['point']} does not match "
                f"flag_on {name} minus strict {name} ({gap})"
            )
        markets[market] = {
            "metric": name,
            "strict": strict_markets[market],
            "flag_on": flag_markets[market],
            "naive_last10": naive_markets[market],
            "flag_on_minus_strict": versus_strict,
            "flag_on_minus_naive_last10": versus_naive,
        }

    code, reading, text = decide_openers(markets)
    gained_validation = rows_gaining_game_odds_feature(strict_valid, flag_valid)
    gained_scored = rows_gaining_game_odds_feature(strict_scored, flag_scored)
    return {
        "ticket": "SPO-161",
        "stacked_on": "PR 139 (SPO-155) at a6da92b. Merge this after that PR.",
        "question": (
            "Do placeholder-era game-odds openers stamped exactly at tip "
            "improve the pregame baseline?"
        ),
        "recommendation_code": code,
        "reading": reading,
        "recommendation": text,
        "production_flag_changed": False,
        "admit_placeholder_openers_default": False,
        "enables_placeholder_openers": False,
        "placeholder_era_before": era_before.isoformat(),
        "placeholder_era_source": era_source,
        "placeholder_era_needs_confirmation": True,
        "placeholder_era_evidence": PLACEHOLDER_ERA_EVIDENCE,
        "tip_tolerance_seconds": 0,
        "ran_against_database": False,
        "library": "scikit-learn",
        "library_version": sklearn.__version__,
        "python_version": sys.version.split()[0],
        "seed": seed,
        "bootstrap_draws": draws,
        "bootstrap_cluster": "game date",
        "bootstrap_cluster_count": cluster_count,
        "bootstrap_percentile": "2.5 and 97.5, linear",
        "command": DOCUMENTED_COMMAND,
        "feature_columns": list(_FEATURES),
        "strict_features_actually_fit": list(strict_fit.features_actually_fit),
        "strict_features_dropped": list(strict_fit.features_dropped_all_missing_in_train),
        "flag_on_features_actually_fit": list(flag_fit.features_actually_fit),
        "flag_on_features_dropped": list(flag_fit.features_dropped_all_missing_in_train),
        "coverage": {
            "definition": (
                "A validation row gains a game-odds feature when any of "
                "opening_spread_home, opening_total, team_implied_points, or "
                "opp_implied_points is null on the strict row and not null on the flag_on row."
            ),
            "validation_rows": int(len(strict_valid)),
            "scored_rows": int(len(strict_scored)),
            "validation_rows_with_any_game_odds_value_strict": rows_with_any_odds_value(strict_valid),
            "validation_rows_with_any_game_odds_value_flag_on": rows_with_any_odds_value(flag_valid),
            "validation_rows_gaining_a_game_odds_feature": gained_validation,
            "scored_rows_gaining_a_game_odds_feature": gained_scored,
        },
        "split": {
            "train_season": 2024,
            "train_season_name": "2024-25",
            "validation_season": 2025,
            "validation_season_name": "2025-26",
            "excluded_season": 2026,
            "excluded_season_name": "2026-27",
            "train_seasons_present": train_seasons,
            "selection_seasons_present": scored_seasons,
            "season_2026_27_rows": excluded,
            "season_2026_27_used_for_training_or_selection": used_later,
            "train_rows": int(len(strict_train)),
            "validation_rows": int(len(strict_valid)),
            "scored_rows": int(len(strict_scored)),
        },
        "scored_row_rule": (
            "Season 2025 regular-season pregame rows where every catalog label is "
            "present and the last-10/last-5 naive exists for every sum market. "
            "strict, flag_on, and naive_last10 are scored on this same set. "
            "Season 2026-27 is not in it."
        ),
        "markets": markets,
    }


def run_openers(
    strict: pd.DataFrame,
    flag_on: pd.DataFrame,
    lines: Sequence[object],
    *,
    seed: int = SEED,
    draws: int = DEFAULT_BOOTSTRAP_DRAWS,
    era_before: date = DEFAULT_PLACEHOLDER_ERA_BEFORE,
    era_source: str = "documented_default",
) -> dict[str, object]:
    """Score the three arms and return the aggregate payload.

    Raises:
        OpenerAblationError: a column is missing, 2026-27 is used, the two
            exports are not one row set, or the bootstrap inputs are bad.
            ``KeyError`` from a missing column is rewritten to this type.
    """
    try:
        return _run_openers(
            strict,
            flag_on,
            lines,
            seed=seed,
            draws=draws,
            era_before=era_before,
            era_source=era_source,
        )
    except OpenerAblationError:
        raise
    except (AblationError, BaselineError) as exc:
        raise OpenerAblationError(str(exc)) from exc
    except KeyError as exc:
        name = exc.args[0] if exc.args else "unknown"
        raise OpenerAblationError(f"dataset is missing column {name}") from exc


def render_report(payload: Mapping[str, object]) -> str:
    """Render aggregate Markdown. It has no player rows."""
    coverage = payload["coverage"]
    split = payload["split"]
    if not isinstance(coverage, dict) or not isinstance(split, dict):
        raise OpenerAblationError("coverage or split is missing")
    lines = [
        "# SPO-161 placeholder-opener ablation",
        "",
        str(payload["recommendation"]),
        "",
        (
            f"Coverage: {coverage['validation_rows_gaining_a_game_odds_feature']} of "
            f"{coverage['validation_rows']} validation rows gain a game-odds feature under the flag. "
            f"Strict has a game-odds value on {coverage['validation_rows_with_any_game_odds_value_strict']} rows. "
            f"Flag on has one on {coverage['validation_rows_with_any_game_odds_value_flag_on']} rows."
        ),
        "",
        (
            f"Shared scored rows: {split['scored_rows']}. "
            f"Season 2026-27 rows in the files: {split['season_2026_27_rows']}. "
            f"Used for training or selection: {split['season_2026_27_used_for_training_or_selection']}."
        ),
        "",
        str(payload["scored_row_rule"]),
        "",
        (
            f"Bootstrap: {payload['bootstrap_draws']} draws, seed {payload['seed']}, "
            f"clusters on game date ({payload['bootstrap_cluster_count']} dates). "
            "The 95% CI is the 2.5 and 97.5 percentiles. "
            "A negative delta means flag_on has lower error."
        ),
        "",
        (
            f"Placeholder era before {payload['placeholder_era_before']} "
            f"({payload['placeholder_era_source']}). "
            "That date needs confirmation on real data. "
            f"Tip tolerance: {payload['tip_tolerance_seconds']} seconds. "
            "The flag stays off."
        ),
        "",
    ]
    markets = payload["markets"]
    if not isinstance(markets, dict):
        raise OpenerAblationError("markets are missing")
    for market, block in markets.items():
        if not isinstance(block, dict):
            continue
        metric = str(block["metric"])
        strict_block = block["strict"]
        flag_block = block["flag_on"]
        naive_block = block["naive_last10"]
        versus_strict = block["flag_on_minus_strict"]
        versus_naive = block["flag_on_minus_naive_last10"]
        if not all(isinstance(item, dict) for item in (strict_block, flag_block, naive_block, versus_strict, versus_naive)):
            continue
        row_key = "mae_row_count" if metric == "mae" else "brier_row_count"
        lines.append(
            f"- flag_on {market} {metric.upper()} {flag_block[metric]} on {flag_block[row_key]} rows; "
            f"strict {strict_block[metric]} on {strict_block[row_key]} rows; "
            f"naive_last10 {naive_block[metric]} on {naive_block[row_key]} rows; "
            f"flag_on minus strict {versus_strict['point']} "
            f"(95% CI {versus_strict['ci_low']} to {versus_strict['ci_high']}); "
            f"flag_on minus naive_last10 {versus_naive['point']} "
            f"(95% CI {versus_naive['ci_low']} to {versus_naive['ci_high']})."
        )
    lines.append("")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    """Return the CLI parser."""
    parser = argparse.ArgumentParser(
        prog="python -m app.ml.ablation_openers",
        description=(
            "Compare strict game-odds features, placeholder-era tip openers, "
            "and the last-10 naive on one shared row set."
        ),
    )
    parser.add_argument("--strict-dataset", required=True, type=Path, help="Export built with the flag off.")
    parser.add_argument("--flag-on-dataset", required=True, type=Path, help="Export built with the flag on.")
    parser.add_argument("--lines", type=Path, default=None, help="Optional JSON prop lines for grading only.")
    parser.add_argument("--out", required=True, type=Path, help="Aggregate JSON path.")
    parser.add_argument("--report", type=Path, default=None, help="Optional Markdown report path.")
    parser.add_argument("--seed", type=int, default=SEED, help="Model seed and bootstrap seed. Default: 158.")
    parser.add_argument(
        "--bootstrap-draws",
        type=int,
        default=DEFAULT_BOOTSTRAP_DRAWS,
        help="Date-cluster bootstrap draws B. Default: 5000.",
    )
    parser.add_argument(
        "--placeholder-era-before",
        default=None,
        help=(
            "Recorded in the output. Does not re-filter rows. "
            "Omitted means 2026-01-01, which is not a measured date."
        ),
    )
    return parser


def _era(text: str | None) -> tuple[date, str]:
    if text is None:
        return DEFAULT_PLACEHOLDER_ERA_BEFORE, "documented_default"
    try:
        return date.fromisoformat(text), "cli"
    except ValueError as exc:
        raise OpenerAblationError("placeholder-era-before must be YYYY-MM-DD") from exc


def main(argv: list[str] | None = None) -> int:
    """CLI entry. Returns 0 on a finished ablation and 1 on a data error."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    try:
        era_before, era_source = _era(args.placeholder_era_before)
        payload = run_openers(
            load_dataset(args.strict_dataset),
            load_dataset(args.flag_on_dataset),
            load_prop_lines(args.lines),
            seed=args.seed,
            draws=args.bootstrap_draws,
            era_before=era_before,
            era_source=era_source,
        )
        write_metrics(payload, args.out)
        if args.report is not None:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(render_report(payload), encoding="utf-8")
    except (OpenerAblationError, AblationError, BaselineError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except KeyError as exc:
        name = exc.args[0] if exc.args else "unknown"
        print(f"dataset is missing column {name}", file=sys.stderr)
        return 1
    print(str(payload["recommendation"]))
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
