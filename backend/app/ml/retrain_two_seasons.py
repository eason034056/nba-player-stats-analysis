"""Retrain the pregame baseline on 2024-25 plus the start of 2025-26.

One cutoff date splits the rows. Train is every 2024-25 regular-season
pregame row, plus 2025-26 regular-season pregame rows on or before the
cutoff. Validation is 2025-26 regular-season pregame rows strictly after
the cutoff. Season 2026-27 raises. The fit uses ``fit_baseline`` when the
arm's extra columns are absent on the training rows, and ``fit_arm`` when
an extra column has a training value. This module does not fit a second
kind of model.

Six arms share one validation mask: every catalog label is present and
the last-10 naive exists for every sum market. Prop lines are columns on
the export only when that export was built with ``--include-prop-lines``.
``--real-opener-window`` scores that same mask again on the game dates
where the data owner says real prop openers exist. This command does not
open a database.

Run from ``backend/``::

    DATABASE_URL="" python -m app.ml.retrain_two_seasons \\
        --dataset tests/fixtures/spo162/strict.json \\
        --dataset-placeholder tests/fixtures/spo162/placeholder.json \\
        --dataset-exclude-props-at-t tests/fixtures/spo162/exclude.json \\
        --cutoff 2026-01-15 \\
        --real-opener-window 2026-01-27:2026-03-22 \\
        --out ../docs/decisions/SPO-162/synthetic_metrics.json \\
        --report ../docs/decisions/SPO-162/synthetic_report.md
"""

from __future__ import annotations

import argparse
import json
import logging
import shlex
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from app.dsn import redact_secrets
from app.ml.ablation_injury import (
    PLAYER_P_OUT,
    AblationError,
    _naive_ready,
    _pinball_half,
    _require_unique,
    assert_frame_allowed,
    assert_same_scored_rows,
    fit_arm,
    numeric_matrix,
    official_coverage_count,
    row_keys,
)
from app.ml.ablation_openers import (
    OpenerAblationError,
    _series_equal,
    date_cluster_bootstrap_delta,
    rows_with_any_odds_value,
)
from app.ml.absence import ABSENCE_FEATURE_COLUMNS, OFFICIAL_COUNT_COLUMNS
from app.ml.baseline import (
    BINARY_MARKETS,
    EXCLUDED_SEASON,
    SUM_MARKETS,
    BaselineError,
    _numeric_array,
    headline_feature_names,
    label_column,
    naive_column,
    positive_rate,
    score_probability,
    score_regression,
)
from app.ml.features import COUNT_COLUMNS, form_column_names
from app.ml.game_odds import ODDS_COLUMNS, ODDS_VALUE_COLUMNS
from app.ml.labels import CATALOG_MARKETS, label_column_names
from app.ml.prop_lines import prop_line_column, prop_line_column_names
from app.ml.train_baseline import (
    FittedBaseline,
    _missing_columns,
    _params,
    _predict_probability,
    _predict_regression,
    _take_columns,
    REGRESSOR_PARAMS,
    _redact_provenance,
    fit_baseline,
    load_dataset,
    write_metrics,
)

logger = logging.getLogger(__name__)

DEFAULT_CUTOFF = date(2026, 1, 15)
RETRAIN_SEED = 162
DEFAULT_BOOTSTRAP_DRAWS = 5000
MIN_VALIDATION_DATES = 8
PROP_TICKET_THRESHOLD = 0.20
# Data owner, 2026-12-02. Inclusive game dates. Playoffs are out of scope.
DEFAULT_REAL_OPENER_START = date(2026, 1, 27)
DEFAULT_REAL_OPENER_END = date(2026, 3, 22)
REAL_OPENER_SOURCE = "data owner, 2026-12-02"
PROP_ARMS = frozenset({"odds", "both", "both_placeholder", "both_exclude_exact_t"})


@dataclass(frozen=True, slots=True)
class DateWindow:
    """Inclusive game-date window. ``start`` and ``end`` use the split's date column."""

    start: date
    end: date


DEFAULT_REAL_OPENER_WINDOWS = (
    DateWindow(DEFAULT_REAL_OPENER_START, DEFAULT_REAL_OPENER_END),
)


def parse_real_opener_windows(text: str) -> tuple[DateWindow, ...]:
    """Parse ``START:END`` windows. Several windows are separated by commas.

    Both ends are inclusive. The dates are calendar dates, the same values
    the split reads from the ``date`` column.

    Raises:
        RetrainError: a window is empty, a date is not ``YYYY-MM-DD``, or
            the end is before the start.
    """
    chunks = [part.strip() for part in text.split(",") if part.strip()]
    if not chunks:
        raise RetrainError("real-opener window is empty")
    windows: list[DateWindow] = []
    for chunk in chunks:
        if chunk.count(":") != 1:
            raise RetrainError(
                f"real-opener window {chunk!r} must be YYYY-MM-DD:YYYY-MM-DD"
            )
        start_text, end_text = chunk.split(":")
        try:
            start = date.fromisoformat(start_text)
            end = date.fromisoformat(end_text)
        except ValueError as exc:
            raise RetrainError("real-opener window dates must be YYYY-MM-DD") from exc
        if start > end:
            raise RetrainError(f"real-opener window {chunk} ends before it starts")
        windows.append(DateWindow(start, end))
    return tuple(windows)


def date_in_windows(value: date, windows: Sequence[DateWindow]) -> bool:
    """Return whether one game date falls inside any inclusive window."""
    return any(window.start <= value <= window.end for window in windows)


def real_opener_mask(frame: pd.DataFrame, windows: Sequence[DateWindow]) -> pd.Series:
    """Return a row mask for game dates inside ``windows``.

    The mask uses the ``date`` column, the same field the split uses.
    It does not apply the shared scored-row mask. Intersect the two
    before scoring.
    """
    flags = [date_in_windows(as_date(value), windows) for value in frame["date"].tolist()]
    return pd.Series(flags, index=frame.index, dtype=bool)
# A CI that clears 0 by less than this is a tie. It is floating-point dust,
# not a real gap in MAE or Brier.
CI_TIE_ABS = 1e-9
_REPO_ROOT = Path(__file__).resolve().parents[3]
_MARKETS = tuple(SUM_MARKETS) + tuple(BINARY_MARKETS)
CANDIDATE_ORDER = ("injury", "odds", "both")

BOX_SOURCE_RULE = (
    "Strict export. Schedule and box-score form only. "
    "No game odds, no prop line, no official injury columns."
)
INJURY_SOURCE_RULE = (
    "Strict export, absence-source reported. Box-score columns plus "
    "team_missing_minutes, team_missing_share_<market>, opp_missing_minutes, "
    "rot_out_n, rot_q_n, unmatched_listed_n, injury_report_missing, and "
    "player_injury_p_out mapped from player_injury_status."
)
ODDS_SOURCE_RULE = (
    "Strict export. Box-score columns, opening game-odds columns, and "
    "prop_line_<market> when the export was built with --include-prop-lines. "
    "The prop filter is snapshot_at <= T, the same comparison as game odds. "
    "Exactly T is in."
)
BOTH_SOURCE_RULE = (
    "Strict export. Official injury columns plus opening game odds plus "
    "the prop line at or before T. Official injury rows on the real database "
    "currently have no player ids. This arm is not tuned for that."
)
PLACEHOLDER_SOURCE_RULE = (
    "Same columns as both, read from the export built with "
    "--admit-placeholder-openers. Prop lines stay on snapshot_at <= T. "
    "The flag does not admit prop rows."
)
EXCLUDE_EXACT_T_SOURCE_RULE = (
    "Same columns as both, read from the export built with "
    "--include-prop-lines --exclude-props-at-T. A prop snapshot at exactly "
    "T is dropped. A snapshot after T stays out. The flag defaults off."
)


class RetrainError(ValueError):
    """The two-season retrain inputs break a split, a mask, or a feature rule."""


@dataclass(frozen=True, slots=True)
class Arm:
    """One comparison arm.

    ``feature_columns`` is the matrix order, shared by every market.
    ``source_rule`` says which export those columns are read from.
    ``dataset`` is ``strict``, ``placeholder``, or ``exclude_exact_t``.
    """

    name: str
    feature_columns: tuple[str, ...]
    source_rule: str
    dataset: str
    uses_injury: bool
    uses_odds: bool
    uses_prop_line: bool


@dataclass(frozen=True, slots=True)
class TimeSplit:
    """Rows after the cutoff, source, and season-type filters.

    ``train`` dates are on or before ``cutoff``. ``validation`` dates are
    strictly after ``cutoff``. Season 2026-27 is not in either frame.
    """

    cutoff: date
    train: pd.DataFrame
    validation: pd.DataFrame
    excluded_not_pregame: pd.DataFrame
    excluded_not_regular: pd.DataFrame
    ignored_other: pd.DataFrame


def box_score_feature_names() -> tuple[str, ...]:
    """Schedule and played-game means. Game odds are not in this list."""
    return ("is_home",) + COUNT_COLUMNS + form_column_names()


def injury_feature_names() -> tuple[str, ...]:
    """Box-score columns plus the official injury columns the export writes."""
    return (
        box_score_feature_names()
        + ABSENCE_FEATURE_COLUMNS
        + OFFICIAL_COUNT_COLUMNS
        + (PLAYER_P_OUT,)
    )


def odds_feature_names() -> tuple[str, ...]:
    """Box-score columns, opening game odds, and every market's prop line."""
    return box_score_feature_names() + ODDS_COLUMNS + prop_line_column_names()


def both_feature_names() -> tuple[str, ...]:
    """Injury columns, opening game odds, and every market's prop line."""
    return injury_feature_names() + ODDS_COLUMNS + prop_line_column_names()


def arm_specs() -> tuple[Arm, ...]:
    """Return the arms in comparison order.

    ``both_exclude_exact_t`` is arm (d'): the both columns, with prop lines
    from the export that drops snapshots stamped exactly at T.
    """
    specs = (
        Arm("box_score", box_score_feature_names(), BOX_SOURCE_RULE, "strict", False, False, False),
        Arm("injury", injury_feature_names(), INJURY_SOURCE_RULE, "strict", True, False, False),
        Arm("odds", odds_feature_names(), ODDS_SOURCE_RULE, "strict", False, True, True),
        Arm("both", both_feature_names(), BOTH_SOURCE_RULE, "strict", True, True, True),
        Arm(
            "both_placeholder",
            both_feature_names(),
            PLACEHOLDER_SOURCE_RULE,
            "placeholder",
            True,
            True,
            True,
        ),
        Arm(
            "both_exclude_exact_t",
            both_feature_names(),
            EXCLUDE_EXACT_T_SOURCE_RULE,
            "exclude_exact_t",
            True,
            True,
            True,
        ),
    )
    for arm in specs:
        if len(arm.feature_columns) != len(set(arm.feature_columns)):
            raise RetrainError(f"{arm.name} feature list has a duplicate")
    return specs


def as_date(value: object) -> date:
    """Return the calendar day of one game-date cell.

    A ``datetime`` that carries a timezone is converted to UTC first, and
    that UTC calendar day is returned. ``2026-01-16 03:00 UTC`` is 16
    January, even when that instant is still 15 January in New York. A
    naive ``datetime`` keeps the day written on it. A ``date``, or a
    string whose first ten characters are ``YYYY-MM-DD``, also keeps that
    written day. ``build_dataset`` stores ``games.date`` that way, not as
    a tip timestamp.

    Do not pass ``datetime_utc``. A tip at 19:00 in New York is 00:00 UTC
    the next day, so this function would move that game onto the next
    calendar day. Every call in this module reads the ``date`` column.

    Raises:
        RetrainError: the cell is missing or not a date.
    """
    if value is None:
        raise RetrainError("a row has no game date")
    try:
        if pd.isna(value):
            raise RetrainError("a row has no game date")
    except TypeError:
        pass
    if isinstance(value, datetime):
        if value.tzinfo is not None and value.tzinfo.utcoffset(value) is not None:
            return value.astimezone(timezone.utc).date()
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        try:
            return date.fromisoformat(text[:10])
        except ValueError as exc:
            raise RetrainError(f"game date {value!r} is not a calendar date") from exc
    raise RetrainError(f"game date {value!r} is not a calendar date")


def assert_no_future_season(frame: pd.DataFrame, *, role: str) -> None:
    """Raise when ``frame`` contains season 2026-27 or later.

    The check runs on the input, the training rows, and the rows whose
    metrics pick the baseline. A 2026-27 row is not dropped quietly.

    Raises:
        RetrainError: any season is 2026 or later, or the season column
            is missing.
    """
    if frame.empty:
        return
    if "season" not in frame.columns:
        raise RetrainError(f"{role} frame has no season column")
    try:
        assert_frame_allowed(frame, role=role)
    except AblationError as exc:
        raise RetrainError(str(exc)) from exc


def assert_time_ordered(train_dates: Sequence[date], validation_dates: Sequence[date]) -> None:
    """Raise unless every training date is strictly before every validation date.

    Raises:
        RetrainError: either side is empty, or the ranges touch or overlap.
    """
    if not train_dates or not validation_dates:
        raise RetrainError(
            "cutoff leaves the training split or the validation split empty. "
            "Train needs 2024-25 plus 2025-26 games on or before the cutoff. "
            "Validation needs 2025-26 games strictly after the cutoff."
        )
    latest_train = max(train_dates)
    earliest_validation = min(validation_dates)
    if latest_train >= earliest_validation:
        raise RetrainError(
            "train date is not strictly before every validation date: "
            f"max train {latest_train.isoformat()} and min validation "
            f"{earliest_validation.isoformat()}"
        )


def shared_ready_mask(frame: pd.DataFrame) -> np.ndarray:
    """Return the shared row mask.

    A row is in the mask when every catalog label is present and the
    last-10 (or last-5) naive exists for every sum market. Every arm is
    scored on this same mask.
    """
    return _naive_ready(frame)


def assert_shared_row_mask(key_lists: Mapping[str, Sequence[tuple[object, ...]]]) -> None:
    """Raise when two arms were scored on different player-games.

    Raises:
        RetrainError: the key tuples differ.
    """
    try:
        assert_same_scored_rows(key_lists)
    except AblationError as exc:
        raise RetrainError(str(exc)) from exc


def assert_nba_league(frame: pd.DataFrame, *, role: str) -> None:
    """Raise unless every row has ``league == "nba"``.

    The split used to filter on season only. A non-NBA row is not dropped
    quietly and is not scored.

    Raises:
        RetrainError: the league column is missing, or any row is not ``nba``.
    """
    if frame.empty:
        return
    if "league" not in frame.columns:
        raise RetrainError(f"{role} has no league column")
    bad = sorted({str(value) for value in frame["league"].tolist() if str(value) != "nba"})
    if bad:
        raise RetrainError(
            f"{role} includes league {bad[0]!r}. The split is league == 'nba' only."
        )


def _require_columns(frame: pd.DataFrame, role: str) -> None:
    needed = (
        "league",
        "season",
        "date",
        "bdl_game_id",
        "bdl_player_id",
        "info_source",
        "season_type",
        "as_of",
        *headline_feature_names(),
        *label_column_names(),
    )
    missing = [name for name in needed if name not in frame.columns]
    if missing:
        raise RetrainError(f"{role} dataset is missing columns: " + ", ".join(missing))


def _season_numbers(frame: pd.DataFrame) -> pd.Series:
    seasons = pd.to_numeric(frame["season"], errors="coerce")
    if bool(seasons.isna().any()):
        raise RetrainError("every row needs a season")
    return seasons.astype(int)


def _sort_frame(frame: pd.DataFrame) -> pd.DataFrame:
    copied = frame.copy()
    copied["_spo162_date"] = [as_date(value) for value in copied["date"].tolist()]
    copied = copied.sort_values(
        ["_spo162_date", "bdl_game_id", "bdl_player_id"],
        kind="mergesort",
    )
    return copied.drop(columns=["_spo162_date"]).reset_index(drop=True)


def split_two_seasons(frame: pd.DataFrame, cutoff: date) -> TimeSplit:
    """Split one export at ``cutoff``.

    Train is regular-season ``pregame`` rows from season 2024, plus the
    same kind of row from season 2025 whose game date is on or before
    ``cutoff``. Validation is season 2025, regular season, ``pregame``,
    with a game date strictly after ``cutoff``. A 2024-25 row after the
    cutoff raises, because that season is not a validation season. Season
    2026-27 raises before the masks are applied.

    Args:
        frame: One player-game per row.
        cutoff: Last training date. Validation starts the next day a game
            is played.

    Returns:
        The five groups. Indexes are reset.

    Raises:
        RetrainError: a required column is missing, a row is not ``nba``,
            a 2026-27 row is present, the cutoff sits inside 2024-25, or
            the dates overlap.
    """
    _require_columns(frame, "dataset")
    assert_nba_league(frame, role="dataset")
    try:
        _require_unique(frame, "dataset")
    except AblationError as exc:
        raise RetrainError(str(exc)) from exc
    assert_no_future_season(frame, role="input")
    ordered = _sort_frame(frame)
    seasons = _season_numbers(ordered)
    dates = pd.Series([as_date(value) for value in ordered["date"].tolist()], index=ordered.index)
    pregame = ordered["info_source"].astype(str) == "pregame"
    regular = ordered["season_type"].astype(str) == "regular_season"
    late_train_season = pregame & regular & (seasons == 2024) & (dates > cutoff)
    if bool(late_train_season.any()):
        raise RetrainError(
            "cutoff falls inside 2024-25. Every 2024-25 regular-season "
            "pregame row must stay in train. The default cutoff is 2026-01-15."
        )
    train_mask = pregame & regular & (
        (seasons == 2024) | ((seasons == 2025) & (dates <= cutoff))
    )
    valid_mask = pregame & regular & (seasons == 2025) & (dates > cutoff)
    not_pregame = ~pregame
    not_regular = pregame & ~regular
    used = train_mask | valid_mask | not_pregame | not_regular

    def _take(mask: pd.Series) -> pd.DataFrame:
        return ordered.loc[mask].reset_index(drop=True)

    split = TimeSplit(
        cutoff=cutoff,
        train=_take(train_mask),
        validation=_take(valid_mask),
        excluded_not_pregame=_take(not_pregame),
        excluded_not_regular=_take(not_regular),
        ignored_other=_take(~used),
    )
    assert_no_future_season(split.train, role="training")
    assert_no_future_season(split.validation, role="selection")
    assert_time_ordered(
        [as_date(value) for value in split.train["date"].tolist()],
        [as_date(value) for value in split.validation["date"].tolist()],
    )
    return split


def _injury_signal_names() -> tuple[str, ...]:
    return tuple(name for name in injury_feature_names() if name not in box_score_feature_names())


def fit_arm_models(train: pd.DataFrame, names: Sequence[str], seed: int) -> tuple[FittedBaseline, str]:
    """Fit one arm with the existing trainer.

    The locked headline list, and any wider list whose extra columns are
    all missing on ``train``, goes to :func:`fit_baseline`. Any list that
    keeps an extra column goes to :func:`fit_arm`, which uses the same
    hyperparameters, the same drop rule, and the same model classes.
    Prop lines share that one column list: ``prop_line_<market>`` is the
    line for that market, and a non-null line is visible to every market's
    model because both trainers take one feature list.

    Returns:
        The fitted models and ``fit_baseline`` or ``fit_arm``.

    Raises:
        RetrainError: the training rows break a season or label rule.
    """
    assert_no_future_season(train, role="training")
    chosen = tuple(names)
    headline = tuple(headline_feature_names())
    trainer = "fit_arm"
    if chosen == headline:
        trainer = "fit_baseline"
    elif set(headline).issubset(chosen):
        extras = [name for name in chosen if name not in set(headline)]
        full = numeric_matrix(train, chosen)
        kept, _dropped = _missing_columns(full, chosen)
        if all(name not in set(kept) for name in extras):
            trainer = "fit_baseline"
    try:
        if trainer == "fit_baseline":
            return fit_baseline(train, seed), trainer
        return fit_arm(train, chosen, seed), trainer
    except (BaselineError, AblationError) as exc:
        raise RetrainError(str(exc)) from exc


def _collapsed_reason(arm: Arm, fitted: FittedBaseline) -> str | None:
    """Return why an arm is the same fit as a simpler arm, or None."""
    kept = set(fitted.features_actually_fit)
    injury_names = set(_injury_signal_names())
    injury_kept = not kept.isdisjoint(injury_names)
    signal = (set(ODDS_VALUE_COLUMNS) | set(prop_line_column_names())).intersection(arm.feature_columns)
    market_kept = not kept.isdisjoint(signal)
    if arm.uses_injury and not injury_kept and not arm.uses_odds:
        return "every official injury column was missing on every training row"
    both_names = {"both", "both_placeholder", "both_exclude_exact_t"}
    if arm.name in {"odds", *both_names} and not market_kept and not (arm.uses_injury and injury_kept):
        return "game-odds values and prop lines were missing on every training row"
    if arm.name in both_names and injury_kept and not market_kept:
        return "odds and prop columns were missing, so this arm is not the both arm"
    if arm.name in both_names and market_kept and not injury_kept:
        return "official injury columns were missing, so this arm is not the both arm"
    return None


def _score_predictions(
    frame: pd.DataFrame,
    fitted: FittedBaseline,
    names: Sequence[str],
    train: pd.DataFrame,
    arm_name: str,
    split_name: str,
) -> tuple[dict[str, dict[str, object]], dict[str, np.ndarray]]:
    assert_no_future_season(frame, role="selection")
    full = numeric_matrix(frame, names)
    matrix = _take_columns(full, names, fitted.features_actually_fit)
    markets: dict[str, dict[str, object]] = {}
    predicted_by_market: dict[str, np.ndarray] = {}
    blank_lines = np.full(len(frame), np.nan, dtype=np.float64)
    for market in SUM_MARKETS:
        y = label_column(frame, market)
        predicted = _predict_regression(fitted.models[market], matrix)
        predicted_by_market[market] = predicted
        block = dict(
            score_regression(
                split=split_name,
                y=y,
                predicted=predicted,
                naive=naive_column(frame, market),
                lines=blank_lines,
            )
        )
        block["arm"] = arm_name
        block["pinball_q"] = 0.5
        block["pinball"] = _pinball_half(y, predicted)
        block["pinball_row_count"] = block["rows_scored"]
        if int(block["rows_scored"]) != len(frame):
            raise RetrainError("arms are scored on different row sets")
        markets[market] = block
    for market in BINARY_MARKETS:
        y = label_column(frame, market)
        probability = _predict_probability(fitted.models[market], matrix)
        predicted_by_market[market] = probability
        block = dict(
            score_probability(
                split=split_name,
                y=y,
                probability=probability,
                train_rate=positive_rate(label_column(train, market)),
                lines=blank_lines,
            )
        )
        block["arm"] = arm_name
        if int(block["rows_scored"]) != len(frame):
            raise RetrainError("arms are scored on different row sets")
        markets[market] = block
    return markets, predicted_by_market


def _score_naive(
    frame: pd.DataFrame,
    train: pd.DataFrame,
    split_name: str,
) -> tuple[dict[str, dict[str, object]], dict[str, np.ndarray]]:
    assert_no_future_season(frame, role="selection")
    markets: dict[str, dict[str, object]] = {}
    predicted: dict[str, np.ndarray] = {}
    blank_lines = np.full(len(frame), np.nan, dtype=np.float64)
    for market in SUM_MARKETS:
        naive = naive_column(frame, market)
        y = label_column(frame, market)
        predicted[market] = naive
        block = dict(
            score_regression(
                split=split_name,
                y=y,
                predicted=naive,
                naive=naive,
                lines=blank_lines,
            )
        )
        block["arm"] = "naive_last10"
        block["pinball_q"] = 0.5
        block["pinball"] = _pinball_half(y, naive)
        block["pinball_row_count"] = block["rows_scored"]
        if int(block["rows_scored"]) != len(frame):
            raise RetrainError("arms are scored on different row sets")
        markets[market] = block
    for market in BINARY_MARKETS:
        y = label_column(frame, market)
        rate = positive_rate(label_column(train, market))
        if rate is None:
            raise RetrainError(f"{market} has no training labels for the naive rate")
        probability = np.full(len(frame), rate, dtype=np.float64)
        predicted[market] = probability
        block = dict(
            score_probability(
                split=split_name,
                y=y,
                probability=probability,
                train_rate=rate,
                lines=blank_lines,
            )
        )
        block["arm"] = "naive_last10"
        if int(block["rows_scored"]) != len(frame):
            raise RetrainError("arms are scored on different row sets")
        markets[market] = block
    return markets, predicted


def _per_row_error(frame: pd.DataFrame, market: str, predicted: np.ndarray) -> np.ndarray:
    y = label_column(frame, market)
    if market in SUM_MARKETS:
        return np.abs(y - predicted)
    return (predicted - y) ** 2


def _prop_coverage(frame: pd.DataFrame) -> tuple[int, dict[str, dict[str, float | int]]]:
    any_mask = np.zeros(len(frame), dtype=bool)
    by_market: dict[str, dict[str, float | int]] = {}
    for market in CATALOG_MARKETS:
        name = prop_line_column(market)
        if name not in frame.columns or frame.empty:
            by_market[market] = {"rows": 0, "share": 0.0 if len(frame) else 0.0}
            continue
        present = ~np.isnan(_numeric_array(frame[name]))
        any_mask |= present
        count = int(present.sum())
        by_market[market] = {"rows": count, "share": count / len(frame)}
    return int(any_mask.sum()), by_market


def _coverage_block(frame: pd.DataFrame) -> dict[str, object]:
    rows = int(len(frame))
    if rows == 0:
        return {
            "rows": 0,
            "injury_rows": 0,
            "injury_share": None,
            "game_odds_rows": 0,
            "game_odds_share": None,
            "prop_line_rows": 0,
            "prop_line_share": None,
            "prop_line_by_market": {},
        }
    injury_rows = official_coverage_count(frame)
    odds_rows = rows_with_any_odds_value(frame)
    prop_rows, by_market = _prop_coverage(frame)
    return {
        "rows": rows,
        "injury_rows": injury_rows,
        "injury_share": injury_rows / rows,
        "game_odds_rows": odds_rows,
        "game_odds_share": odds_rows / rows,
        "prop_line_rows": prop_rows,
        "prop_line_share": prop_rows / rows,
        "prop_line_by_market": by_market,
    }


def _regular_pregame(frame: pd.DataFrame, season: int | None = None) -> pd.DataFrame:
    seasons = _season_numbers(frame)
    mask = (frame["info_source"].astype(str) == "pregame") & (
        frame["season_type"].astype(str) == "regular_season"
    )
    if season is not None:
        mask = mask & (seasons == season)
    return frame.loc[mask].reset_index(drop=True)


def prop_coverage_note(
    default_share: float | None,
    exclude_share: float | None,
) -> dict[str, object]:
    """Describe the two prop-line shares. This does not add a flag.

    The default share uses ``snapshot_at <= T``. The exclude share drops
    exact T. A tip-admission flag is not the follow-up: measured prop
    openers are at T, not at tip. ``exact_t_is_load_bearing`` is true when
    the default share is at least 0.20 and the exclude share is below 0.20.
    That means the unverified exactly-T stamp carries most of the column.
    The flag stays off.
    """
    if default_share is None or exclude_share is None:
        load_bearing = None
    else:
        load_bearing = (
            default_share >= PROP_TICKET_THRESHOLD and exclude_share < PROP_TICKET_THRESHOLD
        )
    return {
        "threshold": PROP_TICKET_THRESHOLD,
        "season_2025_prop_line_share_default": default_share,
        "season_2025_prop_line_share_exclude_exact_t": exclude_share,
        "tip_admission_worth_a_ticket": False,
        "exact_t_is_load_bearing": load_bearing,
        "rule": (
            "Prop lines use snapshot_at <= T, the same comparison as game odds. "
            "A tip-admission flag is not worth a ticket: the measured stamps "
            "are at T, not at tip. If the 2025-26 share at or before T is at "
            "least 0.20 and the share after dropping exact T is below 0.20, "
            "the exactly-T stamp is load-bearing and still unverified. "
            "This run does not turn --exclude-props-at-T on."
        ),
    }


def _ci_block(arm_markets: Mapping[str, Mapping[str, object]], market: str, reference: str) -> Mapping[str, object]:
    try:
        market_block = arm_markets[market]
        block = market_block[reference]
    except KeyError as exc:
        raise RetrainError(f"{market} is missing {reference}") from exc
    if not isinstance(block, Mapping):
        raise RetrainError(f"{market} {reference} is not an interval")
    return block


def _beats(arm_markets: Mapping[str, Mapping[str, object]], reference: str) -> bool:
    """True when every sum-market CI is below 0 and no binary CI is above 0.

    A bound within ``CI_TIE_ABS`` of 0 is a tie. Touching 0 is not a win,
    and a gap of about 1e-17 from two equal rates is not a win either.
    """
    for market in SUM_MARKETS:
        block = _ci_block(arm_markets, market, reference)
        high = block.get("ci_high")
        if not isinstance(high, (int, float)) or float(high) >= -CI_TIE_ABS:
            return False
    for market in BINARY_MARKETS:
        block = _ci_block(arm_markets, market, reference)
        low = block.get("ci_low")
        if not isinstance(low, (int, float)) or float(low) > CI_TIE_ABS:
            return False
    return True


def choose_baseline(
    comparisons: Mapping[str, Mapping[str, Mapping[str, object]]],
    *,
    eligible: Mapping[str, bool],
    ineligible_reason: Mapping[str, str],
    cluster_count: int,
    min_validation_dates: int = MIN_VALIDATION_DATES,
    subset_comparisons: Mapping[str, Mapping[str, Mapping[str, object]]] | None = None,
    subset_dates: int | None = None,
) -> dict[str, object]:
    """Pick the baseline from intervals that were defined before the run.

    An arm is a candidate only when it is eligible and it beats both the
    naive last-10 mean and the box-score arm. Beating means every sum
    market's 95% CI for (arm - reference) ends below ``-CI_TIE_ABS``, and
    neither binary market's CI starts above ``CI_TIE_ABS``. A tie, including
    a gap smaller than that dust, is not a win.

    ``injury`` is judged on the full validation intervals. ``odds``,
    ``both``, ``both_placeholder``, and ``both_exclude_exact_t`` are judged
    on ``subset_comparisons``, the real-opener window. That subset is the
    primary evidence. The full-validation intervals for those arms are
    secondary, because prop stamps outside the window are vendor
    placeholders. When ``subset_dates`` is below ``min_validation_dates``,
    those four arms are not measurable and cannot win or open a ticket.

    Candidates are considered from simpler to wider: injury, then odds,
    then both. A wider arm replaces the current winner only when it beats
    that winner on its own evidence. ``both_placeholder`` is never the
    baseline. ``both_exclude_exact_t`` is never the baseline. A gain for
    either one is read from the subset, and only when the subset is
    measurable. The flags stay off.

    Fewer than ``min_validation_dates`` distinct full-validation dates keeps
    the box-score arm even when an arm would otherwise win.

    ``subset_comparisons`` and ``subset_dates`` default to the full
    validation, so a caller that has not split a window still runs the
    same interval arithmetic.

    Returns:
        The decision dict. ``code`` is ``keep_box_score``,
        ``baseline_injury``, ``baseline_odds``, or ``baseline_both``.
    """
    subset = comparisons if subset_comparisons is None else subset_comparisons
    opener_dates = cluster_count if subset_dates is None else subset_dates
    props_measurable = opener_dates >= min_validation_dates

    def _table(name: str) -> Mapping[str, Mapping[str, object]] | None:
        if name in PROP_ARMS:
            if not props_measurable or name not in subset:
                return None
            return subset[name]
        if name not in comparisons:
            return None
        return comparisons[name]

    candidates: list[str] = []
    for name in CANDIDATE_ORDER:
        if not eligible.get(name, False):
            continue
        markets = _table(name)
        if markets is None:
            continue
        if _beats(markets, "versus_naive") and _beats(markets, "versus_box_score"):
            candidates.append(name)
    winner: str | None = None
    replaced: list[str] = []
    if candidates:
        winner = candidates[0]
        for name in candidates[1:]:
            markets = _table(name)
            if markets is not None and _beats(markets, f"versus_{winner}"):
                replaced.append(f"{name} beat {winner}")
                winner = name
    placeholder_gain = False
    exclude_gain = False
    if props_measurable:
        if "both_placeholder" in subset and eligible.get("both_placeholder", False):
            placeholder_gain = _beats(subset["both_placeholder"], "versus_both")
        if "both_exclude_exact_t" in subset and eligible.get("both_exclude_exact_t", False):
            exclude_gain = _beats(subset["both_exclude_exact_t"], "versus_both")
    too_few_dates = cluster_count < min_validation_dates
    would = winner if winner is not None else "box_score"
    if too_few_dates or winner is None:
        code = "keep_box_score"
        selected = "box_score"
    else:
        code = f"baseline_{winner}"
        selected = winner
    text = _decision_text(
        code=code,
        selected=selected,
        would=would,
        winner=winner,
        too_few_dates=too_few_dates,
        cluster_count=cluster_count,
        min_validation_dates=min_validation_dates,
        placeholder_gain=placeholder_gain,
        exclude_gain=exclude_gain,
        replaced=replaced,
        props_measurable=props_measurable,
        subset_dates=opener_dates,
    )
    return {
        "code": code,
        "selected_arm": selected,
        "would_have_selected": would,
        "candidates": candidates,
        "replaced": replaced,
        "placeholder_gain_needs_ticket": placeholder_gain,
        "placeholder_flag_stays_off": True,
        "exclude_exact_t_needs_ticket": exclude_gain,
        "exclude_props_at_t_stays_off": True,
        "production_flags_changed": False,
        "min_validation_dates": min_validation_dates,
        "validation_dates": cluster_count,
        "too_few_validation_dates": too_few_dates,
        "real_opener_game_dates": opener_dates,
        "props_measurable": props_measurable,
        "prop_evidence": "real_opener_subset" if props_measurable else "not_measurable",
        "full_validation_prop_results": "secondary",
        "eligible": {name: bool(eligible.get(name, False)) for name in (
            "box_score",
            "injury",
            "odds",
            "both",
            "both_placeholder",
            "both_exclude_exact_t",
        )},
        "ineligible_reason": {key: value for key, value in ineligible_reason.items() if value},
        "text": text,
    }


def _decision_text(
    *,
    code: str,
    selected: str,
    would: str,
    winner: str | None,
    too_few_dates: bool,
    cluster_count: int,
    min_validation_dates: int,
    placeholder_gain: bool,
    exclude_gain: bool,
    replaced: Sequence[str],
    props_measurable: bool,
    subset_dates: int,
) -> str:
    placeholder = (
        " The placeholder arm beat the both arm on the real-opener subset. "
        "The flag stays off. A follow-up ticket has to separate a real open time from a tip stamp."
        if placeholder_gain
        else " The placeholder arm is not the baseline. The flag stays off."
    )
    excluded = (
        " The exactly-T exclusion beat the both arm on the real-opener subset. "
        "The flag stays off until a follow-up ticket accepts that cut."
        if exclude_gain
        else " The exactly-T exclusion is not the baseline. That flag stays off."
    )
    if props_measurable:
        props = (
            " Prop arms use the real-opener subset as the primary evidence. "
            "Full-validation results on placeholder-stamped props are secondary."
        )
    else:
        date_word = "game date" if subset_dates == 1 else "game dates"
        props = (
            f" Prop arms are not measurable. The real-opener window has {subset_dates} "
            f"{date_word} and the rule needs at least {min_validation_dates}. "
            "Full-validation results on placeholder-stamped props are secondary."
        )
    placeholder = placeholder + excluded + props
    if too_few_dates and winner is not None:
        return (
            f"Keep the box-score arm. The {winner} arm would have won on the intervals, "
            f"but validation has {cluster_count} game dates and the rule needs at least "
            f"{min_validation_dates}. Do not switch the baseline on a thin date set."
            + placeholder
        )
    if too_few_dates:
        return (
            f"Keep the box-score arm. Validation has {cluster_count} game dates "
            f"and the rule needs at least {min_validation_dates}. No arm beat the "
            "naive last-10 mean and the box-score arm on every sum market. A tie is not a win."
            + placeholder
        )
    if code == "keep_box_score":
        return (
            "Keep the box-score arm. No injury, odds, or both arm beat the naive "
            "last-10 mean and the box-score arm on every sum market. A tie is not a win."
            + placeholder
        )
    wider = f" Wider replacement: {'; '.join(replaced)}." if replaced else ""
    return (
        f"Use the {selected} arm as the new baseline. Its 95% CI is entirely below 0 "
        "against the naive last-10 mean and against the box-score arm on every sum market, "
        "and it is not worse on double-double or triple-double."
        + wider
        + placeholder
    )


def _metric_value(block: Mapping[str, object], market: str) -> float:
    key = "mae" if market in SUM_MARKETS else "brier"
    value = block.get(key)
    if not isinstance(value, (int, float)):
        raise RetrainError(f"{market} is missing {key}")
    return float(value)


def _check_gap(market: str, point: object, left: float, right: float) -> None:
    if not isinstance(point, (int, float)):
        raise RetrainError(f"{market} bootstrap point is missing")
    if abs(float(point) - (left - right)) > 1e-6:
        raise RetrainError(
            f"{market} bootstrap point {point} does not match the metric gap {left - right}"
        )


def _eligible(
    arm: Arm,
    fitted: FittedBaseline,
    scored_coverage: Mapping[str, object],
) -> tuple[bool, str]:
    if arm.name == "box_score":
        return True, ""
    collapsed = _collapsed_reason(arm, fitted)
    if collapsed is not None:
        return False, collapsed
    injury_rows = int(scored_coverage["injury_rows"])
    odds_rows = int(scored_coverage["game_odds_rows"])
    prop_rows = int(scored_coverage["prop_line_rows"])
    if arm.uses_injury and injury_rows == 0:
        return False, "official injury coverage is 0 on the scored validation rows"
    market_rows = odds_rows + prop_rows
    if arm.name == "odds" and market_rows == 0:
        return False, "game-odds and prop-line coverage are 0 on the scored validation rows"
    if arm.name in {"both", "both_placeholder", "both_exclude_exact_t"} and market_rows == 0:
        return False, "the both arm has no game-odds value and no prop line on the scored rows"
    return True, ""


def _align_scored(strict_scored: pd.DataFrame, other_validation: pd.DataFrame) -> pd.DataFrame:
    wanted = row_keys(strict_scored)
    positions = {key: index for index, key in enumerate(row_keys(other_validation))}
    missing = [key for key in wanted if key not in positions]
    if missing:
        raise RetrainError(
            f"placeholder export is missing {len(missing)} scored player-games"
        )
    order = [positions[key] for key in wanted]
    return other_validation.iloc[order].reset_index(drop=True)


def _assert_same_except(
    left: pd.DataFrame,
    right: pd.DataFrame,
    role: str,
    allowed: set[str],
    allowed_note: str,
) -> None:
    if set(left.columns) != set(right.columns):
        raise RetrainError(
            f"{role}: the two exports have different columns. {allowed_note}"
        )
    if row_keys(left) != row_keys(right):
        raise RetrainError(f"{role}: the two exports are not the same player-games")
    for name in left.columns:
        if name in allowed:
            continue
        if not _series_equal(left[name], right[name]):
            raise RetrainError(
                f"{role}: the exports differ on {name}. {allowed_note}"
            )


def _assert_same_except_odds(left: pd.DataFrame, right: pd.DataFrame, role: str) -> None:
    _assert_same_except(
        left,
        right,
        role,
        set(ODDS_COLUMNS),
        "Build both with the same flags except --admit-placeholder-openers. "
        "Only opening game-odds columns may differ.",
    )


def _assert_same_except_props(left: pd.DataFrame, right: pd.DataFrame, role: str) -> None:
    _assert_same_except(
        left,
        right,
        role,
        set(prop_line_column_names()),
        "Build both with --include-prop-lines. Only the exclude file sets "
        "--exclude-props-at-T. Only prop_line_<market> columns may differ.",
    )


def overlay_injury(base: pd.DataFrame, injury: pd.DataFrame) -> pd.DataFrame:
    """Copy official injury columns from ``injury`` onto ``base`` by player-game.

    Raises:
        RetrainError: a base key is missing, or an injury column is missing.
    """
    try:
        _require_unique(base, "dataset")
        _require_unique(injury, "dataset-injury")
    except AblationError as exc:
        raise RetrainError(str(exc)) from exc
    index = {key: row for key, row in zip(row_keys(injury), injury.to_dict(orient="records"), strict=False)}
    keys = row_keys(base)
    missing = [key for key in keys if key not in index]
    if missing:
        raise RetrainError(f"dataset-injury is missing {len(missing)} player-games")
    columns = ABSENCE_FEATURE_COLUMNS + OFFICIAL_COUNT_COLUMNS + ("player_injury_status",)
    absent = [name for name in columns if name not in injury.columns]
    if absent:
        raise RetrainError("dataset-injury is missing columns: " + ", ".join(absent))
    out = base.copy()
    for name in columns:
        out[name] = [index[key].get(name) for key in keys]
    return out.reset_index(drop=True)


def _season_list(frame: pd.DataFrame) -> list[int]:
    if frame.empty:
        return []
    return sorted({int(value) for value in frame["season"].tolist()})


def resolve_code_version(explicit: str | None = None) -> str:
    """Return a short git SHA, or ``unknown`` when git cannot answer."""
    if explicit is not None and explicit.strip():
        return explicit.strip()
    try:
        output = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=_REPO_ROOT,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
    except (subprocess.SubprocessError, OSError):
        return "unknown"
    sha = output.strip()
    if not sha or any(character not in "0123456789abcdef" for character in sha.lower()):
        return "unknown"
    return sha


def format_command(argv: Sequence[str]) -> str:
    """Return the CLI text with passwords masked."""
    text = "python -m app.ml.retrain_two_seasons"
    if argv:
        text = f"{text} {shlex.join(argv)}"
    return redact_secrets(text)


def _path_text(path: Path | None) -> str | None:
    if path is None:
        return None
    return redact_secrets(str(path))


def _window_coverage(
    frame: pd.DataFrame,
    windows: Sequence[DateWindow],
    season: int | None = None,
) -> dict[str, dict[str, object]]:
    """Prop and odds coverage inside the windows and outside them.

    The rows are regular-season pregame rows. ``season`` limits the count
    to one season number. A game on the first or last window date is inside.
    """
    regular = _regular_pregame(frame, season)
    if regular.empty:
        empty = _coverage_block(regular)
        return {"inside": empty, "outside": empty}
    mask = real_opener_mask(regular, windows)
    inside = regular.loc[mask].reset_index(drop=True)
    outside = regular.loc[~mask].reset_index(drop=True)
    return {"inside": _coverage_block(inside), "outside": _coverage_block(outside)}


def _real_opener_section(
    windows: Sequence[DateWindow],
    *,
    rows: int,
    game_dates: int,
    markets: Mapping[str, object],
    inside_regular: Mapping[str, object],
    inside_2025: Mapping[str, object],
) -> dict[str, object]:
    """Aggregate real-opener block. It has no per-row arrays."""
    return {
        "role": (
            "Primary evidence for odds, both, both_placeholder, and "
            "both_exclude_exact_t. box_score and injury stay on the full validation."
        ),
        "full_validation_role": "Secondary for the prop-dependent arms.",
        "windows": [
            {"start": window.start.isoformat(), "end": window.end.isoformat(), "inclusive": True}
            for window in windows
        ],
        "source": REAL_OPENER_SOURCE,
        "date_field": "date",
        "rows": rows,
        "game_dates": game_dates,
        "props_measurable": game_dates >= MIN_VALIDATION_DATES,
        "status": "scored" if rows else "empty",
        "markets": markets,
        "prop_line_coverage": {
            "regular_pregame": inside_regular,
            "season_2025_regular_pregame": inside_2025,
        },
    }


def _evaluate_rows(
    frames: Mapping[str, pd.DataFrame],
    trains: Mapping[str, pd.DataFrame],
    specs: Sequence[Arm],
    fitted_by_arm: Mapping[str, FittedBaseline],
    strict_train: pd.DataFrame,
    split_name: str,
    draws: int,
    seed: int,
) -> tuple[dict[str, dict[str, dict[str, object]]], dict[str, dict[str, object]], int]:
    """Score already fitted arms on one shared row set and bootstrap the gaps.

    ``frames`` are the same player-games in the same order. ``trains`` are
    the full training frames, not a slice of the rows being scored.
    """
    scored_frame = frames["strict"]
    if scored_frame.empty:
        raise RetrainError("bootstrap needs at least one scored row")
    markets_by_arm: dict[str, dict[str, dict[str, object]]] = {}
    errors_by_arm: dict[str, dict[str, np.ndarray]] = {}
    for arm in specs:
        frame = frames[arm.dataset]
        scored, predicted = _score_predictions(
            frame,
            fitted_by_arm[arm.name],
            arm.feature_columns,
            trains[arm.dataset],
            arm.name,
            split_name,
        )
        markets_by_arm[arm.name] = scored
        errors_by_arm[arm.name] = {
            market: _per_row_error(frame, market, predicted[market]) for market in _MARKETS
        }
    naive_markets, naive_predicted = _score_naive(scored_frame, strict_train, split_name)
    naive_errors = {
        market: _per_row_error(scored_frame, market, naive_predicted[market]) for market in _MARKETS
    }
    assert_shared_row_mask(
        {arm.name: row_keys(frames[arm.dataset]) for arm in specs}
        | {"naive_last10": row_keys(scored_frame)}
    )
    comparisons: dict[str, dict[str, dict[str, object]]] = {arm.name: {} for arm in specs}
    market_payload: dict[str, dict[str, object]] = {}
    pairs = (
        ("odds", "injury"),
        ("both", "injury"),
        ("both", "odds"),
        ("both_placeholder", "both"),
        ("both_exclude_exact_t", "both"),
    )
    row_dates = [as_date(value) for value in scored_frame["date"].tolist()]
    cluster_count: int | None = None
    for market in _MARKETS:
        market_payload[market] = {
            "metric": "mae" if market in SUM_MARKETS else "brier",
            "naive_last10": naive_markets[market],
        }
        for arm in specs:
            versus_naive = date_cluster_bootstrap_delta(
                row_dates,
                errors_by_arm[arm.name][market],
                naive_errors[market],
                draws=draws,
                seed=seed,
            )
            versus_box = date_cluster_bootstrap_delta(
                row_dates,
                errors_by_arm[arm.name][market],
                errors_by_arm["box_score"][market],
                draws=draws,
                seed=seed,
            )
            if cluster_count is None:
                cluster_count = int(versus_naive["cluster_count"])
            elif int(versus_naive["cluster_count"]) != cluster_count:
                raise RetrainError("bootstrap cluster counts differ across markets")
            arm_value = _metric_value(markets_by_arm[arm.name][market], market)
            _check_gap(market, versus_naive["point"], arm_value, _metric_value(naive_markets[market], market))
            _check_gap(
                market,
                versus_box["point"],
                arm_value,
                _metric_value(markets_by_arm["box_score"][market], market),
            )
            comparisons[arm.name][market] = {
                "versus_naive": versus_naive,
                "versus_box_score": versus_box,
            }
            market_payload[market][arm.name] = markets_by_arm[arm.name][market]
            market_payload[market][f"{arm.name}_minus_naive"] = versus_naive
            market_payload[market][f"{arm.name}_minus_box_score"] = versus_box
        for left_name, right_name in pairs:
            versus = date_cluster_bootstrap_delta(
                row_dates,
                errors_by_arm[left_name][market],
                errors_by_arm[right_name][market],
                draws=draws,
                seed=seed,
            )
            _check_gap(
                market,
                versus["point"],
                _metric_value(markets_by_arm[left_name][market], market),
                _metric_value(markets_by_arm[right_name][market], market),
            )
            comparisons[left_name][market][f"versus_{right_name}"] = versus
            market_payload[market][f"{left_name}_minus_{right_name}"] = versus
    if cluster_count is None:
        raise RetrainError("bootstrap did not run")
    return comparisons, market_payload, cluster_count


def run_retrain(
    strict: pd.DataFrame,
    placeholder: pd.DataFrame,
    exclude_exact: pd.DataFrame,
    *,
    cutoff: date = DEFAULT_CUTOFF,
    cutoff_source: str = "default",
    injury: pd.DataFrame | None = None,
    seed: int = RETRAIN_SEED,
    draws: int = DEFAULT_BOOTSTRAP_DRAWS,
    command: str | None = None,
    code_version: str | None = None,
    dataset_path: Path | None = None,
    placeholder_path: Path | None = None,
    exclude_path: Path | None = None,
    injury_path: Path | None = None,
    real_opener_windows: Sequence[DateWindow] | None = None,
) -> dict[str, object]:
    """Fit the six arms and return aggregate metrics.

    Raises:
        RetrainError: the split leaks, a 2026-27 row is present, the arms
            do not share a mask, or a bootstrap input is bad.
    """
    import sklearn

    if draws < 1:
        raise RetrainError("bootstrap draws must be >= 1")
    if injury is not None:
        strict = overlay_injury(strict, injury)
        placeholder = overlay_injury(placeholder, injury)
        exclude_exact = overlay_injury(exclude_exact, injury)
    _require_columns(strict, "dataset")
    _require_columns(placeholder, "dataset-placeholder")
    _require_columns(exclude_exact, "dataset-exclude-props-at-t")
    assert_no_future_season(strict, role="input")
    assert_no_future_season(placeholder, role="input")
    assert_no_future_season(exclude_exact, role="input")
    strict_split = split_two_seasons(strict, cutoff)
    placeholder_split = split_two_seasons(placeholder, cutoff)
    exclude_split = split_two_seasons(exclude_exact, cutoff)
    _assert_same_except_odds(strict_split.train, placeholder_split.train, "training")
    _assert_same_except_odds(strict_split.validation, placeholder_split.validation, "validation")
    _assert_same_except_props(strict_split.train, exclude_split.train, "training exclude")
    _assert_same_except_props(strict_split.validation, exclude_split.validation, "validation exclude")
    ready = shared_ready_mask(strict_split.validation)
    if not bool(ready.any()):
        raise RetrainError("no validation row has labels and a naive projection")
    strict_scored = strict_split.validation.loc[ready].reset_index(drop=True)
    placeholder_scored = _align_scored(strict_scored, placeholder_split.validation)
    exclude_scored = _align_scored(strict_scored, exclude_split.validation)
    assert_shared_row_mask(
        {
            "strict": row_keys(strict_scored),
            "placeholder": row_keys(placeholder_scored),
            "exclude_exact_t": row_keys(exclude_scored),
        }
    )
    assert_no_future_season(strict_scored, role="selection")
    train_seasons = _season_list(strict_split.train)
    scored_seasons = _season_list(strict_scored)
    if any(season >= EXCLUDED_SEASON for season in train_seasons + scored_seasons):
        raise RetrainError("season 2026-27 was used for training or selection")
    split_name = f"validation_after_{cutoff.isoformat()}"
    specs = arm_specs()
    frames = {
        "strict": strict_scored,
        "placeholder": placeholder_scored,
        "exclude_exact_t": exclude_scored,
    }
    trains = {
        "strict": strict_split.train,
        "placeholder": placeholder_split.train,
        "exclude_exact_t": exclude_split.train,
    }
    fitted_by_arm: dict[str, FittedBaseline] = {}
    trainer_by_arm: dict[str, str] = {}
    for arm in specs:
        fitted, trainer = fit_arm_models(trains[arm.dataset], arm.feature_columns, seed)
        fitted_by_arm[arm.name] = fitted
        trainer_by_arm[arm.name] = trainer
    comparisons, market_payload, cluster_count = _evaluate_rows(
        frames,
        trains,
        specs,
        fitted_by_arm,
        strict_split.train,
        split_name,
        draws,
        seed,
    )
    windows = tuple(DEFAULT_REAL_OPENER_WINDOWS if real_opener_windows is None else real_opener_windows)
    opener_flags = real_opener_mask(strict_scored, windows)
    subset_rows = int(opener_flags.sum())
    if subset_rows:
        positions = np.flatnonzero(opener_flags.to_numpy())
        sliced = {
            name: frame.iloc[positions].reset_index(drop=True)
            for name, frame in frames.items()
        }
        shared_keys = set(row_keys(strict_scored))
        subset_keys = row_keys(sliced["strict"])
        if not set(subset_keys).issubset(shared_keys):
            raise RetrainError("real-opener rows are not a subset of the shared mask")
        subset_comparisons, subset_markets, subset_dates = _evaluate_rows(
            sliced,
            trains,
            specs,
            fitted_by_arm,
            strict_split.train,
            f"{split_name}_real_opener",
            draws,
            seed,
        )
    else:
        subset_comparisons = {}
        subset_markets = {}
        subset_dates = 0
    strict_scored_coverage = _coverage_block(strict_scored)
    placeholder_scored_coverage = _coverage_block(placeholder_scored)
    exclude_scored_coverage = _coverage_block(exclude_scored)
    eligible: dict[str, bool] = {}
    reasons: dict[str, str] = {}
    for arm in specs:
        if arm.dataset == "placeholder":
            coverage = placeholder_scored_coverage
        elif arm.dataset == "exclude_exact_t":
            coverage = exclude_scored_coverage
        else:
            coverage = strict_scored_coverage
        ok, reason = _eligible(arm, fitted_by_arm[arm.name], coverage)
        eligible[arm.name] = ok
        reasons[arm.name] = reason
    decision = choose_baseline(
        comparisons,
        eligible=eligible,
        ineligible_reason=reasons,
        cluster_count=cluster_count,
        subset_comparisons=subset_comparisons,
        subset_dates=subset_dates,
    )
    by_season = {
        "strict": {
            "2024": _coverage_block(_regular_pregame(strict, 2024)),
            "2025": _coverage_block(_regular_pregame(strict, 2025)),
        },
        "placeholder": {
            "2024": _coverage_block(_regular_pregame(placeholder, 2024)),
            "2025": _coverage_block(_regular_pregame(placeholder, 2025)),
        },
        "exclude_exact_t": {
            "2024": _coverage_block(_regular_pregame(exclude_exact, 2024)),
            "2025": _coverage_block(_regular_pregame(exclude_exact, 2025)),
        },
    }
    season_2025 = by_season["strict"]["2025"]
    exclude_2025 = by_season["exclude_exact_t"]["2025"]
    prop_share = season_2025.get("prop_line_share")
    exclude_share = exclude_2025.get("prop_line_share")
    prop_share_value = float(prop_share) if isinstance(prop_share, (int, float)) else None
    exclude_share_value = float(exclude_share) if isinstance(exclude_share, (int, float)) else None
    train_dates = [as_date(value) for value in strict_split.train["date"].tolist()]
    valid_dates = [as_date(value) for value in strict_split.validation["date"].tolist()]
    arms_out: dict[str, object] = {}
    for arm in specs:
        fitted = fitted_by_arm[arm.name]
        arms_out[arm.name] = {
            "source_rule": arm.source_rule,
            "dataset": arm.dataset,
            "feature_columns": list(arm.feature_columns),
            "trainer": trainer_by_arm[arm.name],
            "features_actually_fit": list(fitted.features_actually_fit),
            "features_dropped_all_missing_in_train": list(fitted.features_dropped_all_missing_in_train),
            "eligible": eligible[arm.name],
            "ineligible_reason": reasons[arm.name] or None,
        }
    return {
        "ticket": "SPO-162",
        "question": (
            "Which feature arm, trained on 2024-25 plus early 2025-26, "
            "beats the naive last-10 mean and the box-score arm on the rest of 2025-26?"
        ),
        "recommendation_code": decision["code"],
        "recommendation": decision["text"],
        "decision": decision,
        "production_flags_changed": False,
        "ran_against_database": False,
        "real_database_metrics": "PENDING",
        "library": "scikit-learn",
        "library_version": sklearn.__version__,
        "python_version": sys.version.split()[0],
        "seed": seed,
        "bootstrap_draws": draws,
        "bootstrap_cluster": "game date",
        "bootstrap_cluster_count": cluster_count,
        "bootstrap_percentile": "2.5 and 97.5, linear",
        "command": command,
        "code_version": resolve_code_version(code_version),
        "inputs": {
            "dataset": _path_text(dataset_path),
            "dataset_placeholder": _path_text(placeholder_path),
            "dataset_exclude_props_at_t": _path_text(exclude_path),
            "dataset_injury": _path_text(injury_path),
        },
        "hyperparameters": {
            "regressor": _params(REGRESSOR_PARAMS, seed),
            "note": "Same fixed values as fit_baseline. No search. The validation rows are not used to pick a hyperparameter.",
        },
        "split": {
            "rule": "single cutoff. Train dates are on or before the cutoff. Validation dates are strictly after it.",
            "cutoff": cutoff.isoformat(),
            "cutoff_source": cutoff_source,
            "default_cutoff": DEFAULT_CUTOFF.isoformat(),
            "max_train_date": max(train_dates).isoformat(),
            "min_validation_date": min(valid_dates).isoformat(),
            "train_rows": int(len(strict_split.train)),
            "validation_rows": int(len(strict_split.validation)),
            "scored_rows": int(len(strict_scored)),
            "excluded_not_pregame_rows": int(len(strict_split.excluded_not_pregame)),
            "excluded_not_regular_rows": int(len(strict_split.excluded_not_regular)),
            "ignored_other_rows": int(len(strict_split.ignored_other)),
            "train_seasons_present": train_seasons,
            "validation_seasons_present": scored_seasons,
            "season_2026_27_used_for_training_or_selection": False,
            "validation_game_dates": cluster_count,
        },
        "scored_row_rule": (
            "Validation rows where every catalog label is present and the "
            "last-10/last-5 naive exists for every sum market. All six arms "
            "and the naive mean use this same set."
        ),
        "arms": arms_out,
        "coverage": {
            "definition": (
                "injury_share: rows with any non-missing official injury value. "
                "game_odds_share: rows with any non-missing opening spread, total, "
                "or implied points. prop_line_share: rows with any prop_line_<market>. "
                "On the strict export that is snapshot_at <= T. On the exclude "
                "export, exact T is dropped. A zero book count is not a game-odds value."
            ),
            "by_season": by_season,
            "scored_strict": strict_scored_coverage,
            "scored_placeholder": placeholder_scored_coverage,
            "scored_exclude_exact_t": exclude_scored_coverage,
            "by_arm_scored": {
                arm.name: (
                    exclude_scored_coverage
                    if arm.dataset == "exclude_exact_t"
                    else placeholder_scored_coverage
                    if arm.dataset == "placeholder"
                    else strict_scored_coverage
                )
                for arm in specs
            },
        },
        "prop_lines": prop_coverage_note(prop_share_value, exclude_share_value),
        "markets": market_payload,
        "real_opener_subset": _real_opener_section(
            windows,
            rows=subset_rows,
            game_dates=subset_dates,
            markets=subset_markets,
            inside_regular=_window_coverage(strict, windows),
            inside_2025=_window_coverage(strict, windows, season=2025),
        ),
    }


def render_report(payload: Mapping[str, object]) -> str:
    """Render aggregate Markdown. It has no player rows."""
    decision = payload["decision"]
    split = payload["split"]
    coverage = payload["coverage"]
    ticket = payload["prop_lines"]
    if not isinstance(decision, dict) or not isinstance(split, dict) or not isinstance(coverage, dict):
        raise RetrainError("report payload is missing decision, split, or coverage")
    if not isinstance(ticket, dict):
        raise RetrainError("report payload is missing the prop-line ticket rule")
    lines = [
        "# SPO-162 two-season retrain",
        "",
        str(decision["text"]),
        "",
        (
            f"Cutoff {split['cutoff']} ({split['cutoff_source']}). "
            f"Train rows {split['train_rows']}. Validation rows {split['validation_rows']}. "
            f"Shared scored rows {split['scored_rows']}. "
            f"Train dates end {split['max_train_date']}. "
            f"Validation dates start {split['min_validation_date']}. "
            f"Validation game dates: {split['validation_game_dates']}."
        ),
        "",
        str(payload["scored_row_rule"]),
        "",
        (
            f"Bootstrap: {payload['bootstrap_draws']} draws, seed {payload['seed']}, "
            f"clusters on game date ({payload['bootstrap_cluster_count']} dates). "
            "A negative number means the first arm has lower error."
        ),
        "",
        (
            f"Prop-line share on 2025-26 regular-season pregame rows, snapshot_at <= T: "
            f"{ticket['season_2025_prop_line_share_default']}. "
            f"Same rows with exact T excluded: "
            f"{ticket['season_2025_prop_line_share_exclude_exact_t']}. "
            f"Exactly-T stamp is load-bearing: {ticket['exact_t_is_load_bearing']}. "
            f"Tip-admission ticket: {ticket['tip_admission_worth_a_ticket']}."
        ),
        "",
        "This process did not query a database. Real-database metrics are PENDING.",
        "",
    ]
    by_season = coverage["by_season"]
    if isinstance(by_season, dict):
        for source, seasons in by_season.items():
            if not isinstance(seasons, dict):
                continue
            for season, block in seasons.items():
                if not isinstance(block, dict):
                    continue
                lines.append(
                    f"- {source} season {season}: rows {block['rows']}, "
                    f"injury share {block['injury_share']}, "
                    f"game-odds share {block['game_odds_share']}, "
                    f"prop-line share {block['prop_line_share']}."
                )
        lines.append("")
    subset = payload.get("real_opener_subset")
    if isinstance(subset, dict):
        windows = subset.get("windows")
        window_text = ""
        if isinstance(windows, list):
            window_text = ", ".join(
                f"{item['start']}..{item['end']}" for item in windows if isinstance(item, dict)
            )
        lines.append(
            f"Real-opener subset ({subset.get('source')}): {window_text}. "
            f"Rows {subset.get('rows')}. Game dates {subset.get('game_dates')}. "
            f"Prop arms: {subset.get('props_measurable') and 'measurable' or 'not measurable'}."
        )
        coverage_block = subset.get("prop_line_coverage")
        if isinstance(coverage_block, dict):
            for label, seasons in (
                ("regular pregame", coverage_block.get("regular_pregame")),
                ("2025-26 regular pregame", coverage_block.get("season_2025_regular_pregame")),
            ):
                if not isinstance(seasons, dict):
                    continue
                inside = seasons.get("inside")
                outside = seasons.get("outside")
                if isinstance(inside, dict) and isinstance(outside, dict):
                    lines.append(
                        f"- Prop-line share, {label}: inside {inside.get('prop_line_share')} "
                        f"({inside.get('rows')} rows), outside {outside.get('prop_line_share')} "
                        f"({outside.get('rows')} rows)."
                    )
        lines.append("")
        lines.append("Real-opener subset metrics. Primary evidence for prop arms.")
        lines.extend(_market_lines(subset.get("markets")))
        lines.append("")
    markets = payload["markets"]
    lines.append("Full validation. Secondary evidence for prop arms.")
    if not isinstance(markets, dict):
        raise RetrainError("markets are missing")
    lines.extend(_market_lines(markets))
    lines.append("")
    return "\n".join(lines)


def _market_lines(markets: object) -> list[str]:
    """One Markdown line per market. The block is summary stats."""
    if not isinstance(markets, dict):
        return []
    lines: list[str] = []
    for market, block in markets.items():
        if not isinstance(block, dict):
            continue
        metric = str(block["metric"])
        naive = block["naive_last10"]
        if not isinstance(naive, dict):
            continue
        parts = [f"- {market} {metric}"]
        naive_value = naive.get(metric)
        parts.append(f"naive {naive_value}")
        for arm_name in (
            "box_score",
            "injury",
            "odds",
            "both",
            "both_placeholder",
            "both_exclude_exact_t",
        ):
            arm_block = block.get(arm_name)
            if not isinstance(arm_block, dict):
                continue
            extra = ""
            if metric == "mae":
                extra = f", pinball {arm_block.get('pinball')}"
            versus_naive = block.get(f"{arm_name}_minus_naive")
            versus_box = block.get(f"{arm_name}_minus_box_score")
            interval = ""
            if isinstance(versus_naive, dict) and isinstance(versus_box, dict):
                interval = (
                    f", minus naive {versus_naive['point']} "
                    f"[{versus_naive['ci_low']}, {versus_naive['ci_high']}], "
                    f"minus box {versus_box['point']} "
                    f"[{versus_box['ci_low']}, {versus_box['ci_high']}]"
                )
            parts.append(f"{arm_name} {arm_block.get(metric)}{extra}{interval}")
        lines.append("; ".join(parts) + ".")
    return lines


def build_parser() -> argparse.ArgumentParser:
    """Return the CLI parser."""
    parser = argparse.ArgumentParser(
        prog="python -m app.ml.retrain_two_seasons",
        description=(
            "Compare six feature arms on one time-ordered split of 2024-25 and 2025-26. "
            "The command reads dataset files. It does not open a database."
        ),
    )
    parser.add_argument("--dataset", required=True, type=Path, help="Strict export. Placeholder flag off.")
    parser.add_argument(
        "--dataset-placeholder",
        required=True,
        type=Path,
        help="Export built with --admit-placeholder-openers. Same rows. Game odds may differ.",
    )
    parser.add_argument(
        "--dataset-exclude-props-at-t",
        required=True,
        type=Path,
        help=(
            "Export built with --include-prop-lines --exclude-props-at-T. "
            "Same rows as --dataset. Only prop_line columns may differ."
        ),
    )
    parser.add_argument(
        "--dataset-injury",
        type=Path,
        default=None,
        help=(
            "Optional export whose official injury columns replace the ones on both files. "
            "Omit when --dataset already has the reported absence columns."
        ),
    )
    parser.add_argument(
        "--cutoff",
        default=DEFAULT_CUTOFF.isoformat(),
        help=(
            "Last training date, YYYY-MM-DD. Validation games are strictly after this date. "
            f"Default: {DEFAULT_CUTOFF.isoformat()}."
        ),
    )
    parser.add_argument(
        "--real-opener-window",
        default=(
            f"{DEFAULT_REAL_OPENER_START.isoformat()}:{DEFAULT_REAL_OPENER_END.isoformat()}"
        ),
        help=(
            "Inclusive game-date windows START:END, comma-separated. "
            "The dates use the same date column as the split. "
            f"Default: {DEFAULT_REAL_OPENER_START.isoformat()}:"
            f"{DEFAULT_REAL_OPENER_END.isoformat()}. "
            f"Source: {REAL_OPENER_SOURCE}. Playoffs are out of scope."
        ),
    )
    parser.add_argument("--out", required=True, type=Path, help="Aggregate JSON path.")
    parser.add_argument("--report", required=True, type=Path, help="Aggregate Markdown path.")
    parser.add_argument("--seed", type=int, default=RETRAIN_SEED, help="Model seed and bootstrap seed. Default: 162.")
    parser.add_argument(
        "--bootstrap-draws",
        type=int,
        default=DEFAULT_BOOTSTRAP_DRAWS,
        help="Date-cluster bootstrap draws. Default: 5000.",
    )
    parser.add_argument(
        "--code-version",
        default=None,
        help="Short git SHA written into the JSON. Default: git rev-parse --short HEAD.",
    )
    return parser


def _cutoff(text: str) -> tuple[date, str]:
    if text == DEFAULT_CUTOFF.isoformat():
        return DEFAULT_CUTOFF, "default"
    try:
        return date.fromisoformat(text), "cli"
    except ValueError as exc:
        raise RetrainError("cutoff must be YYYY-MM-DD") from exc


def main(argv: list[str] | None = None) -> int:
    """CLI entry. Returns 0 on a finished run and 1 on a data error."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    invocation = list(sys.argv[1:]) if argv is None else list(argv)
    try:
        cutoff, cutoff_source = _cutoff(args.cutoff)
        windows = parse_real_opener_windows(args.real_opener_window)
        injury = load_dataset(args.dataset_injury) if args.dataset_injury is not None else None
        payload = run_retrain(
            load_dataset(args.dataset),
            load_dataset(args.dataset_placeholder),
            load_dataset(args.dataset_exclude_props_at_t),
            cutoff=cutoff,
            cutoff_source=cutoff_source,
            injury=injury,
            seed=args.seed,
            draws=args.bootstrap_draws,
            command=format_command(invocation),
            code_version=args.code_version,
            dataset_path=args.dataset,
            placeholder_path=args.dataset_placeholder,
            exclude_path=args.dataset_exclude_props_at_t,
            injury_path=args.dataset_injury,
            real_opener_windows=windows,
        )
        write_metrics(payload, args.out)
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(render_report(payload), encoding="utf-8")
    except (RetrainError, AblationError, BaselineError, OpenerAblationError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(_redact_provenance(str(exc)), file=sys.stderr)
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
