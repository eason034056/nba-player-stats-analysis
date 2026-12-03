"""Turn stat predictions into over/under bets against a line.

The model is not in this module. The caller has already predicted the
actual stat without using the line. This module only chooses a margin,
scores the bets, and builds the eligibility candidate.

Call :func:`evaluate_edge_picks` for one train/test cut. A walk-forward
calls :func:`choose_margin` on each training block, :func:`assign_picks`
on each test block, and :func:`summarize_picks` on the concatenated picks.

Required columns:

- ``game_date``: calendar date. Rows that share a date are one bootstrap cluster.
- ``prediction``: the model's number for the actual stat. Not a residual.
- ``line``: the prop line known at T. A missing line is not a bet.
- ``actual``: the stat the player finished with.
- ``over_price``: American odds for the over. Missing stays out of ROI.
- ``under_price``: American odds for the under. Missing stays out of ROI.

``edge = prediction - line``. Over when ``edge > margin``. Under when
``edge < -margin``. An edge equal to the margin is not a pick. A result
equal to the line is a push and is left out of the hit rate and the ROI.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date, datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

PREDICTION_COLUMNS: tuple[str, ...] = (
    "game_date",
    "prediction",
    "line",
    "actual",
    "over_price",
    "under_price",
)

# Fixed before any test score. Reported in full. Not chosen on test rows.
MARGIN_GRID: tuple[float, ...] = (0.0, 0.5, 1.0)
# 52.4% at American -110. The exact fraction 110/210 is about 0.5238.
BREAKEVEN_HIT_RATE = 0.524
MIN_ELIGIBLE_DATES = 30
MIN_ELIGIBLE_PICKS = 200
DEFAULT_DRAWS = 2000
DEFAULT_SEED = 164


class EdgePickError(ValueError):
    """The predictions frame cannot be scored as bets."""


def require_prediction_columns(frame: pd.DataFrame) -> None:
    """Raise when a required betting column is missing.

    Raises:
        EdgePickError: ``frame`` is not a DataFrame or a column is absent.
    """
    if not isinstance(frame, pd.DataFrame):
        raise EdgePickError("predictions must be a DataFrame")
    missing = [name for name in PREDICTION_COLUMNS if name not in frame.columns]
    if missing:
        raise EdgePickError("predictions are missing columns: " + ", ".join(missing))


def market_is_eligible(
    hit_rate_ci_low: float | None,
    roi_ci_low: float | None,
    n_dates: int | None,
    n_picks: int | None,
) -> bool:
    """Return the pre-registered eligibility rule for one market.

    Eligible only when the hit-rate interval starts above 52.4%, the ROI
    interval starts above 0, and the scored picks cover at least 30 dates
    and 200 non-push picks. A missing interval is not eligible. Touching
    the threshold is not enough.
    """
    if hit_rate_ci_low is None or roi_ci_low is None:
        return False
    if n_dates is None or n_picks is None:
        return False
    return (
        float(hit_rate_ci_low) > BREAKEVEN_HIT_RATE
        and float(roi_ci_low) > 0.0
        and int(n_dates) >= MIN_ELIGIBLE_DATES
        and int(n_picks) >= MIN_ELIGIBLE_PICKS
    )


def holm_adjust(p_values: Sequence[float | None]) -> list[float | None]:
    """Return Holm-adjusted p-values in the original order.

    None stays None and is not part of the family. The adjusted values are
    monotone in the sorted raw values and are capped at 1.
    """
    indexed = [(index, float(p_value)) for index, p_value in enumerate(p_values) if p_value is not None]
    adjusted: list[float | None] = [None] * len(p_values)
    family = len(indexed)
    if family == 0:
        return adjusted
    indexed.sort(key=lambda item: item[1])
    running = 0.0
    for rank, (index, p_value) in enumerate(indexed):
        value = min(1.0, (family - rank) * p_value)
        running = max(running, value)
        adjusted[index] = running
    return adjusted


def _as_date(value: object) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        try:
            return date.fromisoformat(text[:10])
        except ValueError as exc:
            raise EdgePickError(f"game_date {value!r} is not a calendar date") from exc
    raise EdgePickError(f"game_date {value!r} is not a calendar date")


def _float_column(frame: pd.DataFrame, name: str) -> np.ndarray:
    values: list[float] = []
    for value in frame[name].tolist():
        if value is None:
            values.append(np.nan)
            continue
        try:
            if pd.isna(value):
                values.append(np.nan)
                continue
        except TypeError:
            pass
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise EdgePickError(f"{name} has a value that is not a number") from exc
        values.append(number if math.isfinite(number) else np.nan)
    return np.asarray(values, dtype=np.float64)


def _dates(frame: pd.DataFrame) -> list[date]:
    parsed: list[date] = []
    for value in frame["game_date"].tolist():
        if value is None:
            raise EdgePickError("a predictions row has no game_date")
        try:
            if pd.isna(value):
                raise EdgePickError("a predictions row has no game_date")
        except TypeError:
            pass
        parsed.append(_as_date(value))
    return parsed


def _usable_price(price: float) -> bool:
    """American odds are at or outside 100. Anything else is missing."""
    return bool(np.isfinite(price) and abs(price) >= 100)


def _unit_profit(price: float, won: bool) -> float:
    if not _usable_price(price):
        raise EdgePickError("profit requires American odds at or outside 100")
    if not won:
        return -1.0
    if price > 0:
        return price / 100.0
    return 100.0 / abs(price)


def _sides_from_edge(prediction: np.ndarray, line: np.ndarray, margin: float) -> np.ndarray:
    if margin < 0 or not math.isfinite(margin):
        raise EdgePickError("margin must be a finite number >= 0")
    edge = prediction - line
    sides = np.zeros(edge.shape[0], dtype=np.int8)
    finite = np.isfinite(edge)
    sides[finite & (edge > margin)] = 1
    sides[finite & (edge < -margin)] = -1
    return sides


def assign_picks(
    predictions: pd.DataFrame,
    margin: float = 0.0,
    *,
    force_side: str | None = None,
) -> pd.DataFrame:
    """Return one row per prediction with the chosen side.

    ``force_side`` is ``"over"`` or ``"under"`` for the baselines. Those
    bets ignore ``margin`` and the prediction. The default uses the edge.

    The returned frame keeps ``game_date``, ``side`` (1 over, -1 under,
    0 no pick), and the line, actual, and prices. It does not drop rows.
    """
    require_prediction_columns(predictions)
    if force_side not in (None, "over", "under"):
        raise EdgePickError("force_side must be over, under, or omitted")
    prediction = _float_column(predictions, "prediction")
    line = _float_column(predictions, "line")
    actual = _float_column(predictions, "actual")
    if force_side is None:
        sides = _sides_from_edge(prediction, line, margin)
    else:
        sides = np.zeros(len(predictions), dtype=np.int8)
        lined = np.isfinite(line) & np.isfinite(actual)
        sides[lined] = 1 if force_side == "over" else -1
    dates = _dates(predictions)
    return pd.DataFrame(
        {
            "game_date": dates,
            "side": sides.astype(int),
            "prediction": prediction,
            "line": line,
            "actual": actual,
            "over_price": _float_column(predictions, "over_price"),
            "under_price": _float_column(predictions, "under_price"),
        }
    )


def _settled(picks: pd.DataFrame) -> dict[str, np.ndarray]:
    """Split picks into wins, losses, pushes, and priced profits."""
    side = picks["side"].to_numpy(dtype=np.int8)
    line = picks["line"].to_numpy(dtype=np.float64)
    actual = picks["actual"].to_numpy(dtype=np.float64)
    over = picks["over_price"].to_numpy(dtype=np.float64)
    under = picks["under_price"].to_numpy(dtype=np.float64)
    lined = np.isfinite(line) & np.isfinite(actual) & (side != 0)
    push = lined & (actual == line)
    bet = lined & ~push
    won = bet & (((side == 1) & (actual > line)) | ((side == -1) & (actual < line)))
    lost = bet & ~won
    price = np.where(side == 1, over, under)
    priced = bet & np.array([_usable_price(value) for value in price], dtype=bool)
    profits = np.full(len(picks), np.nan, dtype=np.float64)
    for index in np.flatnonzero(priced):
        profits[index] = _unit_profit(float(price[index]), bool(won[index]))
    dates = list(picks["game_date"])
    return {
        "won": won,
        "lost": lost,
        "push": push,
        "bet": bet,
        "priced": priced,
        "profits": profits,
        "dates": dates,
    }


def date_cluster_bootstrap_mean(
    dates: Sequence[object],
    values: np.ndarray,
    *,
    draws: int = DEFAULT_DRAWS,
    seed: int = DEFAULT_SEED,
    null_threshold: float | None = None,
) -> dict[str, Any]:
    """Bootstrap the mean of ``values`` by resampling game dates.

    Rows that share a calendar date are one cluster. A draw resamples the
    clusters with replacement. The point is the full-sample mean. The 95%
    interval is the 2.5 and 97.5 percentiles (numpy ``linear``). ``seed``
    restarts the generator on every call. One cluster makes the interval
    equal the point.

    When ``null_threshold`` is set, ``p_value_above`` is the one-sided
    bootstrap p-value for ``H0: mean <= null_threshold``, with the ``+1``
    correction. Draws are not returned.

    Raises:
        EdgePickError: the inputs are empty, misaligned, or not finite.
    """
    sample = np.asarray(values, dtype=np.float64)
    if sample.ndim != 1 or sample.size == 0:
        raise EdgePickError("bootstrap needs at least one value")
    if not np.isfinite(sample).all():
        raise EdgePickError("bootstrap values must be finite")
    if draws < 1:
        raise EdgePickError("bootstrap draws must be >= 1")
    if len(dates) != int(sample.size):
        raise EdgePickError("bootstrap dates must align with the values")
    labels = [_as_date(value).isoformat() for value in dates]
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
    draws_out = np.empty(draws, dtype=np.float64)
    for draw in range(draws):
        chosen = rng.integers(0, cluster_count, size=cluster_count)
        idx = np.concatenate([clusters[int(item)] for item in chosen])
        draws_out[draw] = float(np.mean(sample[idx]))
    point = float(np.mean(sample))
    low, high = np.quantile(draws_out, [0.025, 0.975], method="linear")
    p_value = None
    if null_threshold is not None:
        p_value = (1.0 + float(np.sum(draws_out <= null_threshold))) / (draws + 1.0)
    return {
        "point": point,
        "ci_low": float(low),
        "ci_high": float(high),
        "p_value_above": p_value,
        "draws": int(draws),
        "seed": int(seed),
        "cluster": "game date",
        "cluster_count": cluster_count,
        "row_count": int(sample.size),
        "percentile": "2.5 and 97.5, linear",
    }


def _empty_score() -> dict[str, Any]:
    return {
        "hit_rate": None,
        "hit_rate_ci_low": None,
        "hit_rate_ci_high": None,
        "hit_rate_p_value": None,
        "roi": None,
        "roi_ci_low": None,
        "roi_ci_high": None,
        "roi_p_value": None,
        "n_picks": 0,
        "n_pushes": 0,
        "n_priced": 0,
        "n_dates": 0,
        "n_rows": 0,
        "break_even_hit_rate": BREAKEVEN_HIT_RATE,
        "eligible": False,
        "bootstrap_draws": DEFAULT_DRAWS,
        "bootstrap_seed": DEFAULT_SEED,
        "bootstrap_cluster": "game date",
        "cluster_count_hit_rate": 0,
        "cluster_count_roi": 0,
    }


def summarize_picks(
    picks: pd.DataFrame,
    *,
    draws: int = DEFAULT_DRAWS,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Score sides that were already chosen.

    ``picks`` comes from :func:`assign_picks`. Hit rate skips pushes.
    ROI uses priced non-push picks only. Intervals are date-clustered.
    ``eligible`` uses :func:`market_is_eligible` and ignores Holm. Holm
    needs every market, so the caller applies it after this function.
    """
    required = ("game_date", "side", "line", "actual", "over_price", "under_price")
    missing = [name for name in required if name not in picks.columns]
    if missing:
        raise EdgePickError("picks are missing columns: " + ", ".join(missing))
    if draws < 1:
        raise EdgePickError("bootstrap draws must be >= 1")
    settled = _settled(picks)
    won = settled["won"]
    lost = settled["lost"]
    bet = settled["bet"]
    priced = settled["priced"]
    n_picks = int(bet.sum())
    n_priced = int(priced.sum())
    n_pushes = int(settled["push"].sum())
    bet_dates = [settled["dates"][index] for index in np.flatnonzero(bet)]
    n_dates = len({value.isoformat() for value in bet_dates})
    score = _empty_score()
    score["n_rows"] = int(len(picks))
    score["n_picks"] = n_picks
    score["n_pushes"] = n_pushes
    score["n_priced"] = n_priced
    score["n_dates"] = n_dates
    score["bootstrap_draws"] = int(draws)
    score["bootstrap_seed"] = int(seed)
    if n_picks:
        hits = np.asarray(won[bet], dtype=np.float64)
        hit_boot = date_cluster_bootstrap_mean(
            bet_dates,
            hits,
            draws=draws,
            seed=seed,
            null_threshold=BREAKEVEN_HIT_RATE,
        )
        score["hit_rate"] = hit_boot["point"]
        score["hit_rate_ci_low"] = hit_boot["ci_low"]
        score["hit_rate_ci_high"] = hit_boot["ci_high"]
        score["hit_rate_p_value"] = hit_boot["p_value_above"]
        score["cluster_count_hit_rate"] = hit_boot["cluster_count"]
    if n_priced:
        profit_dates = [settled["dates"][index] for index in np.flatnonzero(priced)]
        profits = settled["profits"][priced]
        roi_boot = date_cluster_bootstrap_mean(
            profit_dates,
            profits,
            draws=draws,
            seed=seed,
            null_threshold=0.0,
        )
        score["roi"] = roi_boot["point"]
        score["roi_ci_low"] = roi_boot["ci_low"]
        score["roi_ci_high"] = roi_boot["ci_high"]
        score["roi_p_value"] = roi_boot["p_value_above"]
        score["cluster_count_roi"] = roi_boot["cluster_count"]
    score["eligible"] = market_is_eligible(
        score["hit_rate_ci_low"],
        score["roi_ci_low"],
        score["n_dates"],
        score["n_picks"],
    )
    return score


def _finite_pair_corr(left: np.ndarray, right: np.ndarray) -> float | None:
    mask = np.isfinite(left) & np.isfinite(right)
    if int(mask.sum()) < 2:
        return None
    if float(np.std(left[mask])) == 0.0 or float(np.std(right[mask])) == 0.0:
        return None
    return float(np.corrcoef(left[mask], right[mask])[0, 1])


def comparison_mae(
    actual: np.ndarray,
    prediction: np.ndarray,
    line: np.ndarray,
    last10: np.ndarray | None = None,
) -> dict[str, float | int | None]:
    """Mean absolute error on the rows whose line is finite.

    The prediction, the line, and the last-10 mean share that row set.
    A row with no line is left out of every number, even when the
    prediction is close to the actual. When any last-10 value is finite,
    a lined row with a missing last-10 is left out of all three so the
    means stay on the same rows.
    """
    actual_values = np.asarray(actual, dtype=np.float64)
    predicted = np.asarray(prediction, dtype=np.float64)
    lines = np.asarray(line, dtype=np.float64)
    mask = np.isfinite(lines) & np.isfinite(actual_values) & np.isfinite(predicted)
    naive: np.ndarray | None
    if last10 is None:
        naive = None
    else:
        naive = np.asarray(last10, dtype=np.float64)
        if naive.shape != mask.shape:
            raise EdgePickError("last10 must have one value per row")
        if bool(np.isfinite(naive).any()):
            mask = mask & np.isfinite(naive)
        else:
            naive = None
    empty: dict[str, float | int | None] = {
        "mae_prediction": None,
        "mae_line": None,
        "mae_last10": None,
        "mae_rows": 0,
    }
    if not bool(mask.any()):
        return empty

    def mean_abs(values: np.ndarray) -> float:
        return float(np.mean(np.abs(actual_values[mask] - values[mask])))

    return {
        "mae_prediction": mean_abs(predicted),
        "mae_line": mean_abs(lines),
        "mae_last10": None if naive is None else mean_abs(naive),
        "mae_rows": int(mask.sum()),
    }


def choose_margin(
    predictions: pd.DataFrame,
    *,
    grid: Sequence[float] = MARGIN_GRID,
) -> dict[str, Any]:
    """Choose ``m`` from training predictions only.

    This function has no test-frame argument. The caller must pass training
    or calibration rows and nothing else. The winner is the highest training
    ROI, then the higher hit rate, then the smaller margin. A grid point
    with no priced pick is skipped. If none qualify, the first grid value
    is returned and ``used_fallback`` is true.

    The grid scores in the result are training scores. They are not a test.
    """
    require_prediction_columns(predictions)
    if not grid:
        raise EdgePickError("margin grid is empty")
    grid_values = tuple(float(value) for value in grid)
    train_scores: list[dict[str, Any]] = []
    best_margin = grid_values[0]
    best_key: tuple[float, float, float] | None = None
    for margin in grid_values:
        summary = summarize_picks(assign_picks(predictions, margin), draws=1, seed=DEFAULT_SEED)
        # Margin choice uses the point ROI, not a bootstrap. One draw keeps
        # the summary shape without pretending the interval chose m.
        train_scores.append(
            {
                "margin": margin,
                "roi": summary["roi"],
                "hit_rate": summary["hit_rate"],
                "n_picks": summary["n_picks"],
                "n_priced": summary["n_priced"],
                "n_dates": summary["n_dates"],
            }
        )
        if summary["n_priced"] < 1 or summary["roi"] is None or summary["hit_rate"] is None:
            continue
        key = (float(summary["roi"]), float(summary["hit_rate"]), -margin)
        if best_key is None or key > best_key:
            best_key = key
            best_margin = margin
    return {
        "margin": best_margin,
        "used_fallback": best_key is None,
        "grid": train_scores,
        "rows": "train",
        "rule": "highest train ROI, then hit rate, then the smaller margin",
    }


def _candidate(
    score: dict[str, Any],
    *,
    ticket_id: str,
    recorded_at: str,
    market: str | None,
    margin: float,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "ticket_id": ticket_id,
        "market": market,
        "eligible": bool(score["eligible"]),
        "hit_rate": score["hit_rate"],
        "roi": score["roi"],
        "hit_rate_ci_low": score["hit_rate_ci_low"],
        "hit_rate_ci_high": score["hit_rate_ci_high"],
        "ci_low": score["hit_rate_ci_low"],
        "ci_high": score["hit_rate_ci_high"],
        "roi_ci_low": score["roi_ci_low"],
        "roi_ci_high": score["roi_ci_high"],
        "n_dates": score["n_dates"],
        "n_picks": score["n_picks"],
        "recorded_at": recorded_at,
        "margin": margin,
    }
    return record


def evaluate_edge_picks(
    predictions: pd.DataFrame,
    *,
    train_mask: Sequence[bool] | None = None,
    margin: float | None = None,
    margin_grid: Sequence[float] = MARGIN_GRID,
    draws: int = DEFAULT_DRAWS,
    seed: int = DEFAULT_SEED,
    ticket_id: str = "SPO-164",
    recorded_at: str | None = None,
    market: str | None = None,
) -> dict[str, Any]:
    """Choose a margin on training rows and score the other rows.

    ``train_mask`` is positional: one flag per row, in the frame's current
    order. True rows choose the margin and are not scored. False rows are
    the test. When ``margin`` is already set, the mask is not used to
    choose it. If the mask is also set, only the false rows are scored.
    If the mask is omitted, every row is scored at that margin.

    The full grid is scored on the test rows and does not change ``margin``.
    Always-over and always-under are scored on the same test rows.

    Raises:
        EdgePickError: the columns or the mask are unusable, or ``margin``
            is omitted and so is ``train_mask``.
    """
    require_prediction_columns(predictions)
    stamp = recorded_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    if margin is None and train_mask is None:
        raise EdgePickError("pass train_mask to choose a margin, or pass margin to score")
    if train_mask is None:
        test = predictions.reset_index(drop=True)
        choice = {
            "margin": float(margin),  # type: ignore[arg-type]
            "used_fallback": False,
            "grid": [],
            "rows": "caller",
            "rule": "margin was passed in and was not chosen here",
        }
    else:
        mask = np.asarray(list(train_mask), dtype=bool)
        if mask.shape != (len(predictions),):
            raise EdgePickError("train_mask must have one flag per row")
        train = predictions.iloc[np.flatnonzero(mask)].reset_index(drop=True)
        test = predictions.iloc[np.flatnonzero(~mask)].reset_index(drop=True)
        if margin is None:
            choice = choose_margin(train, grid=margin_grid)
        else:
            choice = {
                "margin": float(margin),
                "used_fallback": False,
                "grid": [],
                "rows": "caller",
                "rule": "margin was passed in and was not chosen here",
            }
    chosen_margin = float(choice["margin"])
    model = summarize_picks(assign_picks(test, chosen_margin), draws=draws, seed=seed)
    grid_scores = []
    for grid_margin in tuple(float(value) for value in margin_grid):
        grid_score = summarize_picks(assign_picks(test, grid_margin), draws=draws, seed=seed)
        grid_score["margin"] = grid_margin
        grid_scores.append(grid_score)
    always_over = summarize_picks(
        assign_picks(test, force_side="over"),
        draws=draws,
        seed=seed,
    )
    always_under = summarize_picks(
        assign_picks(test, force_side="under"),
        draws=draws,
        seed=seed,
    )
    prediction = _float_column(test, "prediction") if len(test) else np.zeros(0)
    line = _float_column(test, "line") if len(test) else np.zeros(0)
    actual = _float_column(test, "actual") if len(test) else np.zeros(0)
    last10 = _float_column(test, "last10") if "last10" in test.columns else None
    errors = comparison_mae(actual, prediction, line, last10)
    return {
        "market": market,
        "margin": chosen_margin,
        "margin_choice": choice,
        "model": model,
        "grid_on_test": grid_scores,
        "always_over": always_over,
        "always_under": always_under,
        "correlation_prediction_vs_line": _finite_pair_corr(prediction, line),
        "mae_prediction": errors["mae_prediction"],
        "mae_line": errors["mae_line"],
        "mae_last10": errors["mae_last10"],
        "mae_rows": errors["mae_rows"],
        "test_rows": int(len(test)),
        "candidate": _candidate(
            model,
            ticket_id=ticket_id,
            recorded_at=stamp,
            market=market,
            margin=chosen_margin,
        ),
    }
