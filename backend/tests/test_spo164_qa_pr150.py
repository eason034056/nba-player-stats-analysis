"""QA checks for PR 150 / SPO-164. Synthetic rows only. No production edits."""

from __future__ import annotations

import subprocess
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from sklearn.ensemble import HistGradientBoostingRegressor

from app.ml.baseline import SUM_MARKETS
from app.ml.build_dataset import OUTPUT_COLUMNS, output_columns
from app.ml.edge_picks import (
    BREAKEVEN_HIT_RATE,
    DEFAULT_DRAWS,
    DEFAULT_SEED,
    _unit_profit,
    assign_picks,
    date_cluster_bootstrap_mean,
    market_is_eligible,
    summarize_picks,
)
from app.ml.edge_vs_line import (
    EdgeStudyError,
    calendar_weeks,
    run_edge_study,
    training_and_test_masks,
)
from app.ml.line_free import (
    LineFreeError,
    assert_line_free_features,
    is_denied_feature,
    line_free_feature_names,
)
from app.ml.retrain_two_seasons import odds_feature_names, parse_real_opener_windows
from app.ml.sources import PRIOR_DATE, row_is_visible
from tests.spo164_rows import build_rows

_REPO = Path(__file__).resolve().parents[2]
# Full id. A short id is not a ref the remote will fetch.
_BASE = "19b7725d774ab21b77b02c3ab9875ed079b9e3a4"

# Names the deny predicate already rejects. A regression that drops one of
# these from the exact list, the prefixes, or the word list fails here.
_HELD_DENY = (
    "line",
    "opening_line",
    "opening_spread",
    "opening_total",
    "opening_spread_home",
    "team_implied_points",
    "opp_implied_points",
    "vig",
    "implied_prob",
    "implied_probability",
    "line_movement",
    "missing_line",
    "y_player_points",
    "prop_line_player_points",
    "over_odds",
    "under_odds",
    "prop_over_odds_player_points",
    "prop_under_odds_player_points",
)

# Aliases a later allow-list edit could add. The predicate misses these.
# assert_line_free_features still raises today, because they are not on the
# allow-list. The self-check at line_free.py uses is_denied_feature, so the
# same names would pass if they were added to line_free_feature_names.
_ALIAS_DENY = (
    "closing_line",
    "closing_spread",
    "closing_total",
    "closing_odds",
    "foo_odds",
    "player_odds",
    "implied_total",
    "implied_spread",
    "spread",
    "total",
    "price",
    "book",
    "consensus",
    "over_price",
    "under_price",
    "Opening_spread",
    "OPENING_SPREAD",
    "Opening_Line",
    "LINE",
    "Line",
    "Prop_Line_player_points",
    "Team_Implied_points",
    "Y_player_points",
    "prop_line",
    "openingSpread",
    "consensus_line",
    "alt_line",
)


def _git_show(spec: str) -> str:
    """Read one committed file. A shallow checkout fetches that commit first."""
    revision = spec.split(":", 1)[0]
    present = subprocess.run(
        ["git", "cat-file", "-e", revision],
        cwd=_REPO,
        capture_output=True,
        text=True,
    )
    if present.returncode != 0:
        fetched = subprocess.run(
            ["git", "fetch", "--depth", "1", "origin", revision],
            cwd=_REPO,
            capture_output=True,
            text=True,
        )
        if fetched.returncode != 0:
            raise subprocess.CalledProcessError(
                fetched.returncode,
                fetched.args,
                output=fetched.stdout,
                stderr=fetched.stderr,
            )
    return subprocess.check_output(["git", "show", spec], cwd=_REPO, text=True)


def _bet(**kwargs: object) -> dict[str, object]:
    row: dict[str, object] = {
        "game_date": "2026-02-01",
        "prediction": 20.0,
        "line": 10.0,
        "actual": 15.0,
        "over_price": -110,
        "under_price": -110,
    }
    row.update(kwargs)
    return row


def _score(rows: list[dict[str, object]], **kwargs: object) -> dict[str, object]:
    return summarize_picks(assign_picks(pd.DataFrame(rows), 0.0), **kwargs)  # type: ignore[arg-type]


def test_held_deny_names_and_requested_aliases_raise() -> None:
    """The closed allow-list rejects every probed alias, loudly."""
    for name in _HELD_DENY:
        assert is_denied_feature(name) is True
    for name in _ALIAS_DENY:
        with pytest.raises(LineFreeError):
            assert_line_free_features([name])


def test_deny_predicate_catches_closing_odds_price_and_mixed_case() -> None:
    """A bad edit to the allow-list is caught only when is_denied_feature is true.

    Prefixes are matched case-sensitively (line_free.py). Words are a short
    substring list. These aliases are line, price, or game-odds names and
    are not denied, so the self-check would let them through.
    """
    missed = [name for name in _ALIAS_DENY if not is_denied_feature(name)]
    assert missed == []


def test_fixture_odds_never_enter_fit_or_predict_and_retrain_is_not_called(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """opening_*, implied points, prop lines, and prices stay out of X."""
    names_seen: list[tuple[str, ...]] = []
    widths: list[int] = []
    margin_dates: list[set[str]] = []
    real_matrix = __import__("app.ml.edge_vs_line", fromlist=["numeric_matrix"]).numeric_matrix
    real_choose = __import__("app.ml.edge_vs_line", fromlist=["choose_margin"]).choose_margin
    real_fit = HistGradientBoostingRegressor.fit

    def spy_matrix(frame: pd.DataFrame, names: object) -> np.ndarray:
        frozen = tuple(names)  # type: ignore[arg-type]
        names_seen.append(frozen)
        matrix = real_matrix(frame, frozen)
        assert matrix.shape[1] == len(frozen)
        return matrix

    def spy_choose(frame: pd.DataFrame, **kwargs: object) -> dict[str, object]:
        margin_dates.append(set(frame["game_date"].astype(str)))
        return real_choose(frame, **kwargs)

    def spy_fit(self: HistGradientBoostingRegressor, X: object, y: object, sample_weight: object = None) -> object:
        widths.append(int(np.asarray(X).shape[1]))
        return real_fit(self, X, y, sample_weight=sample_weight)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the edge study called the retrain trainer")

    monkeypatch.setattr("app.ml.edge_vs_line.numeric_matrix", spy_matrix)
    monkeypatch.setattr("app.ml.edge_vs_line.choose_margin", spy_choose)
    monkeypatch.setattr(HistGradientBoostingRegressor, "fit", spy_fit)
    monkeypatch.setattr("app.ml.retrain_two_seasons.fit_arm_models", boom)

    frame = pd.DataFrame(build_rows())
    assert {"opening_spread_home", "opening_total", "team_implied_points", "opp_implied_points"} <= set(frame.columns)
    run_edge_study(
        frame,
        cutoff=date(2026, 1, 15),
        windows=parse_real_opener_windows("2026-01-27:2026-03-22"),
        draws=1,
        seed=164,
        synthetic=True,
        recorded_at="2026-12-03T00:00:00+00:00",
    )
    allowed = set(line_free_feature_names())
    assert names_seen
    for names in names_seen:
        assert set(names) <= allowed
        assert not any(is_denied_feature(name) for name in names)
        assert not any(name.startswith(("opening_", "closing_", "prop_", "y_")) for name in names)
        assert "opening_total" not in names
        assert "team_implied_points" not in names
        assert "opp_implied_points" not in names
    assert widths
    assert set(widths) == {21}
    assert margin_dates
    assert len(margin_dates) == 2 * len(SUM_MARKETS)
    for dates in margin_dates:
        assert dates <= {"2026-01-27", "2026-02-03"}
        assert "2026-01-27" in dates
        assert "2026-03-22" not in dates
        assert "2026-04-05" not in dates


def test_retrain_odds_arm_still_names_opening_columns() -> None:
    """The SPO-162 odds arm is unchanged. The line-free list does not use it."""
    odds = set(odds_feature_names())
    free = set(line_free_feature_names())
    opening = {"opening_spread_home", "opening_total", "team_implied_points", "opp_implied_points"}
    assert opening <= odds
    assert opening.isdisjoint(free)
    assert "is_home" in odds and "is_home" in free


def test_one_day_boundary_is_test_only() -> None:
    """The day before D is train. D is test. A <= boundary overlaps and raises."""
    start = date(2026, 2, 3)
    previous = start - timedelta(days=1)
    dates = [previous, start, start]
    train, test = training_and_test_masks(dates, start, start + timedelta(days=6))
    assert list(train) == [True, False, False]
    assert list(test) == [False, True, True]
    train_max = max(day for day, flag in zip(dates, train, strict=True) if flag)
    test_min = min(day for day, flag in zip(dates, test, strict=True) if flag)
    assert test_min - train_max == timedelta(days=1)


def test_week_blocks_share_no_date_and_skip_no_date() -> None:
    weeks = calendar_weeks(date(2026, 1, 27), date(2026, 3, 22))
    assert weeks[0] == (date(2026, 1, 27), date(2026, 2, 2))
    assert weeks[1][0] == date(2026, 2, 3)
    for (_start, end), (nxt, _end) in zip(weeks, weeks[1:], strict=False):
        assert nxt - end == timedelta(days=1)


def test_same_calendar_day_is_not_a_rolling_feature() -> None:
    """Form rows use a strict prior date. The target day and the next day are out."""
    day = date(2026, 2, 3)
    assert row_is_visible(PRIOR_DATE, observed_at=None, row_date=day, target_date=day, as_of=None) is False
    assert (
        row_is_visible(
            PRIOR_DATE,
            observed_at=None,
            row_date=day + timedelta(days=1),
            target_date=day,
            as_of=None,
        )
        is False
    )
    assert (
        row_is_visible(
            PRIOR_DATE,
            observed_at=None,
            row_date=day - timedelta(days=1),
            target_date=day,
            as_of=None,
        )
        is True
    )
    names = set(line_free_feature_names())
    assert "pts" not in names
    assert "y_player_points" not in names
    assert "pts_last_10" in names


def test_roi_uses_the_posted_side_price() -> None:
    """Over uses over_price. Under uses under_price. +150 and -150 are not -110."""
    rows = [
        _bet(game_date="2026-02-01", prediction=20, line=10, actual=15, over_price=150, under_price=-300),
        _bet(game_date="2026-02-02", prediction=5, line=10, actual=4, over_price=-300, under_price=-150),
        _bet(game_date="2026-02-03", prediction=20, line=10, actual=8, over_price=-200, under_price=150),
    ]
    score = _score(rows, draws=20, seed=164)
    assert score["n_picks"] == 3
    assert score["hit_rate"] == pytest.approx(2 / 3)
    assert score["roi"] == pytest.approx((1.5 + 100 / 150 - 1) / 3)
    assert _unit_profit(150, True) == pytest.approx(1.5)
    assert _unit_profit(-150, True) == pytest.approx(100 / 150)
    assert _unit_profit(-110, True) == pytest.approx(100 / 110)
    assert _unit_profit(-110, False) == -1.0
    assert _unit_profit(100, True) == pytest.approx(1.0)
    assert _unit_profit(-100, True) == pytest.approx(1.0)


def test_missing_and_short_prices_stay_out_of_roi() -> None:
    """A missing price is not filled with -110. Hit rate still counts the pick."""
    rows = [
        _bet(game_date="2026-02-01", over_price=None, under_price=None),
        _bet(game_date="2026-02-02", over_price=150, under_price=-110),
        _bet(game_date="2026-02-03", prediction=20, line=10, actual=8, over_price=50, under_price=-110),
    ]
    score = _score(rows, draws=30, seed=164)
    assert score["n_picks"] == 3
    assert score["n_priced"] == 1
    assert score["hit_rate"] == pytest.approx(2 / 3)
    assert score["roi"] == pytest.approx(1.5)
    assert score["n_dates"] == 3


def test_push_is_out_of_hit_rate_roi_and_date_count() -> None:
    rows = [
        _bet(game_date="2026-02-01", prediction=20, line=10, actual=15, over_price=-110, under_price=-110),
        _bet(game_date="2026-02-02", prediction=20, line=10, actual=10, over_price=-110, under_price=-110),
    ]
    score = _score(rows, draws=20, seed=164)
    assert score["n_picks"] == 1
    assert score["n_pushes"] == 1
    assert score["n_dates"] == 1
    assert score["hit_rate"] == 1.0
    assert score["roi"] == pytest.approx(100 / 110)
    assert score["n_priced"] == 1


def test_breakeven_gate_is_0_524_not_the_exact_minus_110_fraction() -> None:
    exact = 110 / 210
    assert exact == pytest.approx(0.5238095238)
    assert BREAKEVEN_HIT_RATE == 0.524
    assert exact < BREAKEVEN_HIT_RATE
    assert market_is_eligible(exact, 0.01, 30, 200) is False
    assert market_is_eligible(0.524, 0.01, 30, 200) is False
    # Stake 1 at -110 breaks even when p * (100/110) - (1-p) = 0.
    assert 110 / 210 == pytest.approx(1 / (1 + 100 / 110))


def test_bootstrap_matches_an_independent_cluster_resample() -> None:
    dates = ["2026-02-01", "2026-02-01", "2026-02-02", "2026-02-03"]
    values = np.array([1.0, 0.0, 0.5, 1.0])
    got = date_cluster_bootstrap_mean(dates, values, draws=2000, seed=164)
    rng = np.random.default_rng(164)
    clusters = [np.array([0, 1]), np.array([2]), np.array([3])]
    draws = np.empty(2000, dtype=np.float64)
    for draw in range(2000):
        chosen = rng.integers(0, 3, size=3)
        idx = np.concatenate([clusters[int(item)] for item in chosen])
        draws[draw] = float(np.mean(values[idx]))
    low, high = np.quantile(draws, [0.025, 0.975], method="linear")
    assert got["draws"] == 2000
    assert got["seed"] == 164
    assert got["cluster"] == "game date"
    assert got["cluster_count"] == 3
    assert got["point"] == pytest.approx(float(np.mean(values)))
    assert got["ci_low"] == pytest.approx(float(low))
    assert got["ci_high"] == pytest.approx(float(high))
    assert DEFAULT_DRAWS == 2000
    assert DEFAULT_SEED == 164


def test_summarize_defaults_restart_seed_164_for_b_2000() -> None:
    rows = [
        _bet(game_date="2026-02-01", prediction=20, line=10, actual=15, over_price=150, under_price=-110),
        _bet(game_date="2026-02-01", prediction=20, line=10, actual=8, over_price=150, under_price=-110),
        _bet(game_date="2026-02-02", prediction=5, line=10, actual=4, over_price=-110, under_price=-150),
        _bet(game_date="2026-02-03", prediction=20, line=10, actual=8, over_price=-200, under_price=150),
        _bet(game_date="2026-02-04", prediction=20, line=10, actual=12, over_price=-130, under_price=110),
        _bet(game_date="2026-02-05", prediction=5, line=10, actual=12, over_price=120, under_price=-140),
    ]
    default = _score(rows)
    explicit = _score(rows, draws=2000, seed=164)
    other = _score(rows, draws=2000, seed=165)
    assert default["bootstrap_draws"] == 2000
    assert default["bootstrap_seed"] == 164
    assert default["roi_p_value"] == explicit["roi_p_value"]
    assert default["hit_rate_p_value"] == explicit["hit_rate_p_value"]
    assert default["roi_p_value"] != other["roi_p_value"]


def test_non_nba_league_raises_and_is_not_filtered_to_nba() -> None:
    rows = build_rows()
    for league in ("wnba", "NBA"):
        changed = [dict(row) for row in rows]
        changed[0]["league"] = league
        with pytest.raises(EdgeStudyError, match="nba"):
            run_edge_study(
                pd.DataFrame(changed),
                cutoff=date(2026, 1, 15),
                windows=parse_real_opener_windows("2026-01-27:2026-03-22"),
                draws=1,
                seed=164,
                synthetic=True,
            )
    dropped = pd.DataFrame(rows).drop(columns=["league"])
    with pytest.raises(EdgeStudyError, match="league"):
        run_edge_study(
            dropped,
            cutoff=date(2026, 1, 15),
            windows=parse_real_opener_windows("2026-01-27:2026-03-22"),
            draws=1,
            seed=164,
            synthetic=True,
        )


def test_default_columns_and_line_sql_match_base_dev() -> None:
    """Side prices are not in the default column list. The line SQL is unchanged."""
    base_build = _git_show(f"{_BASE}:backend/app/ml/build_dataset.py")
    head_build = (_REPO / "backend/app/ml/build_dataset.py").read_text(encoding="utf-8")
    base_props = _git_show(f"{_BASE}:backend/app/ml/prop_lines.py")
    head_props = (_REPO / "backend/app/ml/prop_lines.py").read_text(encoding="utf-8")

    def block(src: str, start_key: str, end_key: str) -> str:
        start = src.index(start_key)
        end = src.index(end_key, start)
        return src[start:end]

    assert block(base_build, "OUTPUT_COLUMNS = (", "\n)\n") == block(head_build, "OUTPUT_COLUMNS = (", "\n)\n")
    assert block(base_props, 'PROP_SNAPSHOT_SQL = """', '"""') == block(
        head_props, 'PROP_SNAPSHOT_SQL = """', '"""'
    )
    assert "PROP_SNAPSHOT_PRICE_SQL" not in base_props
    assert "include_prop_prices" not in base_build
    assert output_columns() == OUTPUT_COLUMNS
    assert output_columns(False) == OUTPUT_COLUMNS
    assert "prop_over_odds_player_points" not in OUTPUT_COLUMNS
    assert "prop_under_odds_player_points" not in OUTPUT_COLUMNS
