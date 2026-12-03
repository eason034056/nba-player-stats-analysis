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
histogram gradient boosting family. Pick hit rate, ROI, and date-cluster
intervals are not computed here. :func:`attach_pick_scores` is the call
site for that scorer after it is merged.
"""

from __future__ import annotations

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
    LINE_COLUMNS,
    NAIVE_COMPONENTS,
    POST_TIP_COLUMNS,
    SUM_MARKETS,
    naive_projection,
)
from app.ml.build_dataset import (
    MULTISEASON_LINE_FREE_END,
    MULTISEASON_LINE_FREE_START,
    assert_multiseason_line_free_span,
)
from app.ml.game_odds import ODDS_COLUMNS
from app.ml.labels import label_column_names
from app.ml.prop_lines import prop_line_column_names
from app.ml.retrain_two_seasons import injury_feature_names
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
SEED = 168

# Games on this date belong to 2026-27. The season integer 2026 is the same ban.
FIRST_EXCLUDED_DATE = date(2026, 10, 1)

# Data owner, 2026-12-02. Both ends are inclusive.
REAL_OPENER_REGULAR_START = date(2026, 1, 27)
REAL_OPENER_REGULAR_END = date(2026, 3, 22)
PLAYOFF_REAL_OPENER_START = date(2026, 6, 3)
PLAYOFF_REAL_OPENER_END = date(2026, 6, 13)

LINE_CLASS_REAL_OPENER = "real_opener"
LINE_CLASS_PLACEHOLDER = "placeholder_first_seen_by_t"
LINE_CLASS_PLAYOFF_OPENER = "playoff_real_opener_out_of_scope"

PICK_SCORER = "spo164_edge_vs_line"
PICK_SCORER_PENDING = {
    "status": "pending",
    "scorer": PICK_SCORER,
    "reason": (
        "SPO-164 edge-vs-line evaluator is not on this branch. "
        "Hit rate, ROI, and date-cluster intervals are not computed here."
    ),
}

DOCUMENTED_EXPORT_COMMAND = (
    "python -m app.ml.build_dataset --dsn-env ML_DATABASE_URL "
    "--seasons 2020:2025 --hours-before-tip 3 --absence-source reported "
    "--out player_games.parquet"
)

_BLOCKED_PREFIXES = ("prop_line_", "opening_", "implied_", "vig_", "line_", "y_")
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

    ``ignored_before_window`` holds regular-season pregame rows from before
    2020-21. Those seasons are not training rows. A 2019-20 game can still
    sit inside a later row's last-10 columns, because the export builds
    those columns from earlier games before this split runs.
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
    """Return the BDL start year of the Oct-Jun season that contains ``game_date``.

    October, November, and December belong to the season that starts that
    calendar year. January through June belong to the season that started
    the previous October. July, August, and September are outside an
    Oct-Jun season.

    Args:
        game_date: The calendar date on the player-game row.

    Returns:
        The season integer stored on ``games.season``. 2024 means 2024-25.

    Raises:
        MultiseasonError: the month is July, August, or September.
    """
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
    """Return the only columns the multi-season model may fit.

    This is the existing injury-arm list: home flag, schedule counts,
    last-5 and last-10 means, absence shares, official injury counts, and
    ``player_injury_p_out``. Opening game odds and ``prop_line_<market>``
    are not in the list.
    """
    return injury_feature_names()


def _blocked_exact() -> frozenset[str]:
    """Column names that are a line, a price, a game-odds field, or a label."""
    names: set[str] = set(ODDS_COLUMNS)
    names.update(LINE_COLUMNS)
    names.update(prop_line_column_names())
    names.update(POST_TIP_COLUMNS)
    names.update(label_column_names())
    names.update(
        {
            "missing_line",
            "line_missing",
            "implied_prob",
            "implied_probability",
            "no_vig_prob",
            "line_movement",
            "vig",
            "spread",
            "total",
            "game_odds_snapshots",
            "player_prop_snapshots",
        }
    )
    return frozenset(names)


def blocked_feature_names(names: Sequence[str]) -> tuple[str, ...]:
    """Return the prop, odds, line, or label names inside ``names``."""
    exact = _blocked_exact()
    found: list[str] = []
    for name in names:
        if name in exact or name.startswith(_BLOCKED_PREFIXES):
            found.append(name)
    return tuple(found)


def assert_line_free_features(names: Sequence[str]) -> None:
    """Raise unless every name is on the box-score and injury list.

    A prop, odds, or line name fails first. Any other name that the
    allow-list does not contain fails next, including a column added to
    the frame by mistake.

    Raises:
        MultiseasonError: a name is blocked, or it is not a line-free feature.
    """
    leaked = blocked_feature_names(names)
    if leaked:
        raise MultiseasonError(
            "line-free features include a blocked column: " + ", ".join(leaked)
        )
    allowed = set(line_free_feature_names())
    extra = [name for name in names if name not in allowed]
    if extra:
        raise MultiseasonError(
            "line-free features are box-score and injury columns only. Rejected: "
            + ", ".join(extra)
        )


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
        MultiseasonError: ``names`` is not a line-free list.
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
    """Return paired MAE of the model and of the last-10 mean.

    A row counts for a sum market only when ``actual``, ``predicted``, and
    ``naive_last10`` are all present. The two means use that same set of
    rows. A missing last-10 is left out of both means. It is not filled
    with zero. Binary markets are omitted. This function does not compute
    a hit rate, a return, or an interval.

    Args:
        records: Prediction records from :func:`prediction_records`.

    Returns:
        One block per sum market, with ``mae``, ``naive_last10_mae``, and
        ``row_count``.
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
            blocks[market] = {"mae": None, "naive_last10_mae": None, "row_count": 0}
            continue
        model_error = 0.0
        naive_error = 0.0
        for row in paired:
            actual = _json_number(row["actual"])
            predicted = _json_number(row["predicted"])
            naive = _json_number(row["naive_last10"])
            assert actual is not None and predicted is not None and naive is not None
            model_error += abs(actual - predicted)
            naive_error += abs(actual - naive)
        count = len(paired)
        blocks[market] = {
            "mae": model_error / count,
            "naive_last10_mae": naive_error / count,
            "row_count": count,
        }
    return blocks


def attach_pick_scores(
    records: Sequence[Mapping[str, object]],
    evaluator: Callable[[Sequence[Mapping[str, object]]], Mapping[str, object]] | None = None,
) -> dict[str, object]:
    """Hand prediction records to the pick evaluator.

    The default evaluator is not on this branch. The return value says
    pending and has no hit rate, ROI, or interval. Pass the SPO-164
    function after that branch merges. This function does not import it.

    Args:
        records: One record per player-game and market.
        evaluator: Callable that scores those records. ``None`` leaves the
            scores pending.

    Returns:
        The evaluator's mapping, or the pending marker.
    """
    if evaluator is None:
        return dict(PICK_SCORER_PENDING)
    scored = evaluator(records)
    return dict(scored)


def split_multiseason(frame: pd.DataFrame) -> MultiseasonSplit:
    """Split player-game rows into train, validation, and one test.

    A row enters train when it is regular season, ``info_source`` is
    ``pregame``, and its season is 2020, 2021, 2022, or 2023. Season 2024
    is validation. Season 2025 is the test. The date on the row must fall
    in the Oct-Jun season named by the season integer. Season 2026, and
    any date on or after 2026-10-01, raises. The row is not dropped and
    does not enter a fold.

    Args:
        frame: One row per player-game, with the export's identity columns.

    Returns:
        The split. Training dates are strictly before each score window.

    Raises:
        MultiseasonError: a required column is missing, a 2026-27 row is
            present, a date disagrees with its season, a player-game is
            duplicated, the train window is empty, or a fold would train
            on a date at or after its first score date.
    """
    missing = [name for name in _REQUIRED_COLUMNS if name not in frame.columns]
    if missing:
        raise MultiseasonError("frame is missing columns: " + ", ".join(missing))
    if frame.empty:
        raise MultiseasonError("the training split has no rows")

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

    regular = work["season_type"].astype(str) == HEADLINE_SEASON_TYPE
    excluded_not_regular = work.loc[~regular]
    rest = work.loc[regular]
    pregame = rest["info_source"].astype(str) == HEADLINE_INFO_SOURCE
    excluded_not_pregame = rest.loc[~pregame]
    eligible = rest.loc[pregame]

    ignored = eligible.loc[eligible["_season"] < MULTISEASON_LINE_FREE_START]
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
            records.append(
                {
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
                    "evaluation_line": _json_number(row.get(line_column)),
                    "line_class": line_class_for(day),
                    "line_is_feature": False,
                }
            )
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


def run_multiseason(
    frame: pd.DataFrame,
    *,
    seed: int = SEED,
    command: str = "",
    code_version: str | None = None,
) -> dict[str, object]:
    """Fit the line-free family and write prediction records plus MAE.

    The export span is checked first, so a 2026-27 request fails before a
    fold is built. Hyperparameters are the locked family. They are not
    searched on 2024-25. Pick scores stay pending.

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
        MultiseasonError: the span, the split, or the feature list is illegal,
            or validation or test has no rows.
    """
    assert_multiseason_line_free_span(MULTISEASON_LINE_FREE_START, MULTISEASON_LINE_FREE_END)
    names = line_free_feature_names()
    assert_line_free_features(names)
    split = split_multiseason(frame)
    if split.validation.empty or split.test.empty:
        raise MultiseasonError(
            "validation and test each need at least one pregame regular-season row"
        )
    fitted = fit_arm(split.train, names, seed)
    records: list[dict[str, object]] = []
    for fold in split.folds():
        records.extend(prediction_records(fold, fitted, names))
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
        "dataset_export_span": {
            "season_start": MULTISEASON_LINE_FREE_START,
            "season_end": MULTISEASON_LINE_FREE_END,
        },
        "dataset_export_command": mask_command_string(DOCUMENTED_EXPORT_COMMAND),
        "split_choice": "train_2020_21_through_2023_24_validate_2024_25_test_2025_26_once",
        "split": _split_summary(split),
        "features": list(names),
        "feature_count": len(names),
        "features_actually_fit": list(fitted.features_actually_fit),
        "features_dropped_all_missing_in_train": list(fitted.features_dropped_all_missing_in_train),
        "injury_coverage_by_season": injury_coverage_by_season(folded),
        "mae_vs_last10": {
            "validation": mae_vs_last10([row for row in records if row["fold"] == "validation"]),
            "test": mae_vs_last10([row for row in records if row["fold"] == "test"]),
        },
        "line_class_counts": line_class_counts(records),
        "pick_scores": attach_pick_scores(records),
        "prediction_count": len(records),
        "hyperparameters_searched": False,
        "pick_metrics_computed": False,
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
