"""SPO-164 edge versus the line. Fixtures are synthetic."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.ml.baseline import LINE_COLUMNS, headline_feature_names
from app.ml.build_dataset import OUTPUT_COLUMNS, DatasetError, assemble_dataset, build_parser, output_columns
from app.ml.edge_picks import (
    BREAKEVEN_HIT_RATE,
    PREDICTION_COLUMNS,
    assign_picks,
    choose_margin,
    comparison_mae,
    date_cluster_bootstrap_mean,
    evaluate_edge_picks,
    holm_adjust,
    market_is_eligible,
)
from app.ml.edge_vs_line import (
    fit_edge_models,
    choose_scaled_margin,
    injury_coverage,
    margin_hit_grid_edge,
    prediction_table,
    predict_market,
    render_report,
    run_edge_study,
    scaled_margin_grid,
    split_training_dates,
    training_and_test_masks,
    training_residual_sd,
)
from app.ml.game_odds import ODDS_COLUMNS
from app.ml.labels import CATALOG_MARKETS
from app.ml.line_free import (
    LineFreeError,
    assert_line_free_features,
    denied_line_feature_names,
    is_denied_feature,
    line_free_feature_names,
)
from app.ml.load import ActualRecord, GameRecord, StatRecord
from app.ml.prop_lines import (
    PROP_SNAPSHOT_SQL,
    PropSnapshot,
    median_prop_prices_at_t,
    prices_at_posted_line,
    prop_line_column_names,
    prop_price_column_names,
)
from app.ml.retrain_two_seasons import RetrainError, parse_real_opener_windows, split_two_seasons
from tests.spo162_rows import strict_rows
from tests.spo164_rows import build_rows

TIP = datetime(2025, 12, 20, 0, 30, tzinfo=UTC)
T = TIP - timedelta(hours=3)


def _predictions(rows: list[dict[str, object]]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def test_allow_list_rejects_prop_odds_and_line_names() -> None:
    allowed = line_free_feature_names()
    assert_line_free_features(allowed)
    denied = set(denied_line_feature_names())
    assert denied.isdisjoint(allowed)
    for name in ODDS_COLUMNS + LINE_COLUMNS + prop_line_column_names() + prop_price_column_names():
        assert is_denied_feature(name)
    assert is_denied_feature("line_movement_6h")
    assert is_denied_feature("missing_line")
    assert is_denied_feature("vig_free_prob")
    assert is_denied_feature("y_player_points")
    assert is_denied_feature("team_implied_moneyline")
    assert is_denied_feature("Closingline") is True
    assert is_denied_feature("CLOSINGLINE") is True
    assert is_denied_feature("n_books") is True
    assert is_denied_feature("vigorous") is False
    assert is_denied_feature("lineup") is False
    with pytest.raises(LineFreeError):
        assert_line_free_features(["is_home", "prop_line_player_points"])
    with pytest.raises(LineFreeError):
        assert_line_free_features(["opening_total"])
    with pytest.raises(LineFreeError):
        assert_line_free_features(["team_implied_points"])


def _constant_feature_frame() -> pd.DataFrame:
    """Line equals the actual, and so do the game-odds columns. Features do not vary."""
    rows = []
    for index in range(50):
        actual = 10 if index < 25 else 30
        row: dict[str, object] = {name: 1 for name in headline_feature_names()}
        row.update({name: None for name in line_free_feature_names() if name not in row})
        row["league"] = "nba"
        row["season"] = 2025
        row["date"] = "2026-02-01"
        row["bdl_game_id"] = 1
        row["bdl_player_id"] = 900001 + index
        row["info_source"] = "pregame"
        row["season_type"] = "regular_season"
        row["as_of"] = "2026-02-01T00:00:00+00:00"
        row["player_injury_status"] = None
        for market in CATALOG_MARKETS:
            row[f"y_{market}"] = actual if market == "player_points" else 0
            row[f"prop_line_{market}"] = actual
            row[f"prop_over_odds_{market}"] = -110
            row[f"prop_under_odds_{market}"] = -110
        row["opening_total"] = actual
        row["opening_spread_home"] = actual
        row["team_implied_points"] = actual
        row["opp_implied_points"] = actual
        rows.append(row)
    return pd.DataFrame(rows)


def test_fitted_matrix_never_receives_the_line_or_the_odds() -> None:
    """A noise-free copy of the line is sitting on the frame. The fit must ignore it."""
    frame = _constant_feature_frame()
    fit = fit_edge_models(frame, seed=164)
    assert_line_free_features(fit.features_actually_fit)
    assert set(fit.features_actually_fit).isdisjoint(denied_line_feature_names())
    assert "prop_line_player_points" not in fit.features_actually_fit
    assert "opening_total" not in fit.features_actually_fit
    predicted = predict_market(fit, frame, "player_points")
    line = frame["prop_line_player_points"].to_numpy(dtype=float)
    if float(np.std(predicted)) == 0.0:
        correlation = None
    else:
        correlation = float(np.corrcoef(predicted, line)[0, 1])
    assert correlation is None or abs(correlation) < 0.5
    copying = float(np.corrcoef(line, line)[0, 1])
    assert copying == pytest.approx(1.0)


def test_margin_is_chosen_on_train_rows_only() -> None:
    """Train prefers margin 1. The test rows prefer margin 0. The combined frame must not."""
    def row(edge: float, won: bool, day: str) -> dict[str, object]:
        line = 10.0
        prediction = line + edge
        actual = line + 3 if won else line - 3
        return {
            "game_date": day,
            "prediction": prediction,
            "line": line,
            "actual": actual,
            "over_price": -110,
            "under_price": -110,
        }

    train = [
        row(2.0, True, "2026-01-01"),
        row(0.2, False, "2026-01-02"),
    ]
    test = [
        row(2.0, False, "2026-02-01"),
        row(0.2, True, "2026-02-02"),
    ]
    assert choose_margin(_predictions(train), grid=(0.0, 1.0))["margin"] == 1.0
    assert choose_margin(_predictions(test), grid=(0.0, 1.0))["margin"] == 0.0
    combined = _predictions(train + test)
    scored = evaluate_edge_picks(
        combined,
        train_mask=[True, True, False, False],
        margin_grid=(0.0, 1.0),
        draws=20,
        seed=164,
    )
    assert scored["margin"] == 1.0
    assert scored["model"]["n_picks"] == 1
    assert scored["model"]["hit_rate"] == 0.0


def test_edge_equal_to_the_margin_is_not_a_pick_and_a_push_is_skipped() -> None:
    frame = _predictions(
        [
            {
                "game_date": "2026-02-01",
                "prediction": 11.0,
                "line": 10.0,
                "actual": 12.0,
                "over_price": -110,
                "under_price": -110,
            },
            {
                "game_date": "2026-02-01",
                "prediction": 11.0,
                "line": 10.0,
                "actual": 10.0,
                "over_price": -110,
                "under_price": -110,
            },
        ]
    )
    on_the_margin = assign_picks(frame.iloc[[0]], margin=1.0)
    assert int(on_the_margin["side"].iloc[0]) == 0
    pushed = summarize_from(frame, margin=0.0)
    assert pushed["n_picks"] == 1
    assert pushed["n_pushes"] == 1
    assert pushed["hit_rate"] == 1.0
    assert pushed["roi"] == pytest.approx(100 / 110)


def summarize_from(frame: pd.DataFrame, margin: float) -> dict[str, object]:
    from app.ml.edge_picks import summarize_picks

    return summarize_picks(assign_picks(frame, margin), draws=20, seed=164)


def test_two_sided_minus_110_roi_is_the_mean_of_win_and_loss() -> None:
    frame = _predictions(
        [
            {
                "game_date": "2026-02-01",
                "prediction": 12.0,
                "line": 10.0,
                "actual": 14.0,
                "over_price": -110,
                "under_price": -110,
            },
            {
                "game_date": "2026-02-02",
                "prediction": 12.0,
                "line": 10.0,
                "actual": 8.0,
                "over_price": -110,
                "under_price": -110,
            },
        ]
    )
    score = summarize_from(frame, margin=0.0)
    assert score["n_picks"] == 2
    assert score["hit_rate"] == 0.5
    assert score["roi"] == pytest.approx((100 / 110 - 1) / 2)


def test_bootstrap_clusters_rows_that_share_a_date() -> None:
    dates = ["2026-02-01"] * 10 + ["2026-02-02"] * 10
    hits = np.array([1.0] * 10 + [0.0] * 10)
    clustered = date_cluster_bootstrap_mean(dates, hits, draws=2000, seed=164)
    assert clustered["cluster"] == "game date"
    assert clustered["cluster_count"] == 2
    assert clustered["point"] == 0.5
    assert clustered["ci_low"] == 0.0
    assert clustered["ci_high"] == 1.0
    # One date is one cluster, so the interval collapses to the point.
    single = date_cluster_bootstrap_mean(["2026-02-01"] * 10, np.ones(10), draws=50, seed=164)
    assert single["cluster_count"] == 1
    assert single["ci_low"] == single["point"] == single["ci_high"] == 1.0


def test_walk_forward_train_dates_stay_before_the_test_week() -> None:
    dates = [
        date(2026, 1, 20),
        date(2026, 1, 27),
        date(2026, 2, 3),
    ]
    train, test = training_and_test_masks(dates, date(2026, 2, 3), date(2026, 2, 9))
    assert list(train) == [True, True, False]
    assert list(test) == [False, False, True]
    assert max(day for day, flag in zip(dates, train, strict=True) if flag) < min(
        day for day, flag in zip(dates, test, strict=True) if flag
    )


def test_eligibility_matches_the_protocol_thresholds() -> None:
    assert BREAKEVEN_HIT_RATE == 0.524
    assert market_is_eligible(0.524, 0.01, 30, 200) is False
    assert market_is_eligible(0.5240001, 0.01, 30, 200) is True
    assert market_is_eligible(0.60, 0.0, 30, 200) is False
    assert market_is_eligible(0.60, 0.01, 29, 200) is False
    assert market_is_eligible(0.60, 0.01, 30, 199) is False
    assert market_is_eligible(None, 0.01, 30, 200) is False
    adjusted = holm_adjust([0.01, 0.04, 0.03, None])
    assert adjusted[3] is None
    assert adjusted[0] == pytest.approx(0.03)
    assert adjusted[1] == pytest.approx(0.06)
    assert adjusted[2] == pytest.approx(0.06)


def test_split_rejects_a_league_other_than_nba() -> None:
    rows = [dict(row) for row in strict_rows()]
    rows[0]["league"] = "wnba"
    with pytest.raises(RetrainError, match="nba"):
        split_two_seasons(pd.DataFrame(rows), date(2026, 1, 15))


def test_prop_prices_use_the_same_clock_and_default_off() -> None:
    after = T + timedelta(microseconds=1)
    rows = [
        PropSnapshot(
            league="nba",
            bdl_game_id=1,
            bdl_player_id=237,
            book_key="draftkings",
            market="player_points",
            snapshot_kind="opening",
            snapshot_at=T,
            line=10,
            over_odds=-110,
            under_odds=-110,
        ),
        PropSnapshot(
            league="nba",
            bdl_game_id=1,
            bdl_player_id=237,
            book_key="fanduel",
            market="player_points",
            snapshot_kind="opening",
            snapshot_at=T - timedelta(seconds=1),
            line=12,
            over_odds=-130,
            under_odds=-105,
        ),
        PropSnapshot(
            league="nba",
            bdl_game_id=1,
            bdl_player_id=237,
            book_key="betmgm",
            market="player_points",
            snapshot_kind="opening",
            snapshot_at=after,
            line=99,
            over_odds=-300,
            under_odds=-300,
        ),
    ]
    over, under = median_prop_prices_at_t(
        rows,
        league="nba",
        bdl_game_id=1,
        bdl_player_id=237,
        market="player_points",
        as_of=T,
    )
    assert over == -120
    assert under == pytest.approx((-110 + -105) / 2)
    assert output_columns() == OUTPUT_COLUMNS
    assert output_columns(False) == OUTPUT_COLUMNS
    with pytest.raises(DatasetError, match="include_prop_prices"):
        output_columns(False, include_prop_prices=True)
    args = build_parser().parse_args(
        ["--dsn-env", "ML_DATABASE_URL", "--seasons", "2024:2025", "--out", "x.parquet"]
    )
    assert args.include_prop_prices is False
    assert "over_odds" not in " ".join(PROP_SNAPSHOT_SQL.lower().split())


def test_assemble_adds_prices_only_when_asked() -> None:
    props = [
        PropSnapshot(
            league="nba",
            bdl_game_id=1,
            bdl_player_id=237,
            book_key="draftkings",
            market="player_points",
            snapshot_kind="opening",
            snapshot_at=T,
            line=10,
            over_odds=-110,
            under_odds=-120,
        )
    ]
    silent = assemble_dataset(
        [_game()],
        [_stat()],
        _actuals(),
        season_start=2025,
        season_end=2025,
        git_head="spo164",
        include_prop_lines=False,
        prop_snapshots=props,
    )
    assert set(silent.rows[0]) == set(OUTPUT_COLUMNS)
    assert silent.metadata["include_prop_prices"] is False
    priced = assemble_dataset(
        [_game()],
        [_stat()],
        _actuals(),
        season_start=2025,
        season_end=2025,
        git_head="spo164",
        include_prop_lines=True,
        include_prop_prices=True,
        prop_snapshots=props,
    )
    assert priced.rows[0]["prop_line_player_points"] == 10
    assert priced.rows[0]["prop_over_odds_player_points"] == -110
    assert priced.rows[0]["prop_under_odds_player_points"] == -120
    assert "prop_over_odds_player_points" not in OUTPUT_COLUMNS


def test_prediction_columns_are_the_public_contract() -> None:
    assert PREDICTION_COLUMNS == (
        "game_date",
        "prediction",
        "line",
        "actual",
        "over_price",
        "under_price",
    )
    with pytest.raises(Exception, match="missing columns"):
        evaluate_edge_picks(pd.DataFrame({"game_date": ["2026-02-01"]}), margin=0.0)


def _game() -> GameRecord:
    return GameRecord(
        league="nba",
        bdl_game_id=1,
        season=2025,
        game_date=date(2025, 12, 20),
        datetime_utc=TIP,
        season_type="regular_season",
        home_team_id=14,
    )


def _stat() -> StatRecord:
    return StatRecord(
        league="nba",
        bdl_game_id=1,
        bdl_player_id=237,
        bdl_team_id=14,
        season=2025,
        game_date=date(2025, 12, 20),
        dnp=False,
        seconds_played=1800,
        pts=10,
        reb=4,
        ast=5,
        fg3m=1,
        stl=1,
        blk=1,
    )


def _actuals() -> list[ActualRecord]:
    values = {market: 0 for market in CATALOG_MARKETS}
    values["player_points"] = 10
    return [ActualRecord("nba", 1, 237, market, values[market]) for market in CATALOG_MARKETS]


def test_synthetic_study_stays_ineligible_and_does_not_copy_the_line() -> None:
    """The toy line sits far below points, so always-over also wins those bets.

    Threes and steals sit above the actual, so always-under wins and always-over loses.
    Two dates and twenty picks fail the pre-registered count gates.
    """
    frame = pd.DataFrame(build_rows())
    result = run_edge_study(
        frame,
        cutoff=date(2026, 1, 15),
        windows=parse_real_opener_windows("2026-01-27:2026-03-22"),
        draws=20,
        seed=164,
        synthetic=True,
        recorded_at="2026-12-03T00:00:00+00:00",
    )
    walk = result["regime_real_opener_walk_forward"]
    assert len(walk["folds"]) == 2
    for fold in walk["folds"]:
        assert fold["train_max_date"] < fold["test_min_date"]
    points = walk["markets"]["player_points"]
    assert points["model"]["hit_rate"] == 1.0
    assert points["model"]["roi"] == pytest.approx(100 / 110)
    assert points["model"]["n_dates"] == 2
    assert points["model"]["n_picks"] == 20
    assert points["always_over"]["hit_rate"] == 1.0
    assert points["always_under"]["hit_rate"] == 0.0
    assert points["correlation_prediction_vs_line"] == pytest.approx(0.0)
    assert points["candidate"]["eligible"] is False
    assert points["candidate"]["margin"] == 0.0
    threes = walk["markets"]["player_threes"]
    assert threes["always_under"]["hit_rate"] == 1.0
    assert threes["always_over"]["hit_rate"] == 0.0
    assert threes["model"]["hit_rate"] == 1.0
    assert result["regime_spo162_split"]["injury_coverage_train"]["claim_injury_effect"] is False
    assert result["multi_season"] is False
    assert all(row["eligible"] is False for row in result["eligibility_candidates"])
    dumped = str(result)
    assert "900001" not in dumped
    assert "://" not in dumped


def test_prediction_mae_ignores_unlined_rows_with_small_errors() -> None:
    """Unlined rows are close. Lined rows are far. The mean uses only the lined rows."""
    rows = [
        _bet(game_date="2026-02-01", prediction=10.0, line=np.nan, actual=10.1, last10=10.0),
        _bet(game_date="2026-02-01", prediction=10.0, line=np.nan, actual=10.0, last10=10.0),
        _bet(game_date="2026-02-02", prediction=30.0, line=10.0, actual=10.0, last10=40.0),
        _bet(game_date="2026-02-03", prediction=30.0, line=10.0, actual=10.0, last10=40.0),
    ]
    scored = evaluate_edge_picks(pd.DataFrame(rows), margin=0.0, draws=5, seed=164)
    assert scored["mae_rows"] == 2
    assert scored["mae_prediction"] == pytest.approx(20.0)
    assert scored["mae_line"] == pytest.approx(0.0)
    assert scored["mae_last10"] == pytest.approx(30.0)
    direct = comparison_mae(
        np.array([10.1, 10.0, 10.0, 10.0]),
        np.array([10.0, 10.0, 30.0, 30.0]),
        np.array([np.nan, np.nan, 10.0, 10.0]),
        np.array([10.0, 10.0, 40.0, 40.0]),
    )
    assert direct["mae_prediction"] == scored["mae_prediction"]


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


def test_origin_labels_follow_the_synthetic_flag() -> None:
    frame = pd.DataFrame(build_rows())
    common = {
        "cutoff": date(2026, 1, 15),
        "windows": parse_real_opener_windows("2026-01-27:2026-03-22"),
        "draws": 1,
        "seed": 164,
        "recorded_at": "2026-12-03T00:00:00+00:00",
    }
    made = run_edge_study(frame, synthetic=True, **common)
    real = run_edge_study(frame, synthetic=False, **common)
    assert made["ran_against_database"] is False
    assert made["real_database_metrics"] == "PENDING"
    assert "not in this run" in render_report(made)
    assert real["ran_against_database"] is True
    assert real["real_database_metrics"] == "scored from the input dataset"
    real_report = render_report(real)
    assert "not in this run" not in real_report
    assert "not marked synthetic" in real_report


def test_injury_coverage_counts_a_stored_zero() -> None:
    frame = pd.DataFrame(
        {
            "team_missing_minutes": [0.0, 0.0, 12.0],
            "player_injury_status": [None, None, None],
        }
    )
    coverage = injury_coverage(frame)
    assert coverage["zero_counts_as_coverage"] is True
    assert coverage["rows_with_any_injury_value"] == 3
    assert coverage["any_injury_value_share"] == pytest.approx(1.0)


def test_synthetic_rows_are_nba_and_not_2026() -> None:
    rows = build_rows()
    assert rows
    assert {row["league"] for row in rows} == {"nba"}
    assert {row["season"] for row in rows} <= {2024, 2025}
    assert all(int(row["bdl_player_id"]) >= 900001 for row in rows)
    assert "player_name" not in rows[0]


def test_margin_split_keeps_the_later_dates_and_scales_the_grid() -> None:
    """About 80 percent of dates fit. The later dates choose. Units are residual SD."""
    days = [date(2026, 1, day) for day in range(1, 11)]
    fit, held = split_training_dates(days)
    assert len(fit) == 8
    assert list(held) == [date(2026, 1, 9), date(2026, 1, 10)]
    assert fit[-1] < held[0]
    _alone, empty = split_training_dates([date(2026, 1, 1)])
    assert empty == ()
    sd = training_residual_sd(np.array([0.0, 2.0]), np.array([0.0, 0.0]))
    assert sd == pytest.approx(math.sqrt(2.0))
    grid = scaled_margin_grid(2.0)
    assert grid == (0.0, 1.0, 2.0)
    assert margin_hit_grid_edge(0.0, grid, scaled=True) is True
    assert margin_hit_grid_edge(1.0, grid, scaled=True) is False
    assert margin_hit_grid_edge(2.0, grid, scaled=True) is True
    assert scaled_margin_grid(None) == (0.0,)
    assert margin_hit_grid_edge(0.0, (0.0,), scaled=False) is False


def test_posted_line_price_uses_probability_and_skips_a_line_nobody_posted() -> None:
    """-110 and +105 are not averaged as American numbers. A median nobody posted is skipped."""
    mixed = (
        {"line": 10.0, "over": -110, "under": -110},
        {"line": 10.0, "over": 105, "under": 105},
    )
    over, under, posted = prices_at_posted_line(mixed, 10.0)
    assert posted is True
    assert over != pytest.approx((-110 + 105) / 2)
    assert abs(over) >= 100
    median_p = ((110 / 210) + (100 / 205)) / 2
    expected = -100.0 * median_p / (1.0 - median_p)
    assert over == pytest.approx(expected)
    assert under == pytest.approx(expected)
    different_lines = (
        {"line": 10.0, "over": -110, "under": -110},
        {"line": 12.0, "over": -130, "under": 105},
    )
    skipped_over, skipped_under, skipped = prices_at_posted_line(different_lines, 11.0)
    assert skipped is False
    assert skipped_over is None
    assert skipped_under is None
    matched_over, matched_under, matched = prices_at_posted_line(different_lines, 10.0)
    assert matched is True
    assert matched_over == pytest.approx(-110)
    assert matched_under == pytest.approx(-110)
    raw_over, raw_under = median_prop_prices_at_t(
        [
            PropSnapshot(
                league="nba",
                bdl_game_id=1,
                bdl_player_id=1,
                book_key="draftkings",
                market="player_points",
                snapshot_kind="opening",
                snapshot_at=T,
                line=10,
                over_odds=-110,
                under_odds=-110,
            ),
            PropSnapshot(
                league="nba",
                bdl_game_id=1,
                bdl_player_id=1,
                book_key="fanduel",
                market="player_points",
                snapshot_kind="opening",
                snapshot_at=T,
                line=12,
                over_odds=-130,
                under_odds=105,
            ),
        ],
        league="nba",
        bdl_game_id=1,
        bdl_player_id=1,
        market="player_points",
        as_of=T,
    )
    assert raw_over == pytest.approx((-110 + -130) / 2)
    assert raw_under == pytest.approx((-110 + 105) / 2)


def test_prediction_table_drops_a_line_no_book_posted() -> None:
    """The stored median price is not used when quotes name the books."""
    quotes = json.dumps(
        [
            {"book": "draftkings", "line": 10.0, "over": -110, "under": -110},
            {"book": "fanduel", "line": 12.0, "over": -130, "under": 105},
        ]
    )
    frame = pd.DataFrame(
        {
            "date": ["2026-02-01", "2026-02-01"],
            "prop_line_player_points": [11.0, 10.0],
            "prop_over_odds_player_points": [-120.0, -120.0],
            "prop_under_odds_player_points": [-2.5, -2.5],
            "prop_book_quotes_player_points": [quotes, quotes],
            "y_player_points": [20, 20],
        }
    )
    table = prediction_table(frame, "player_points", np.array([20.0, 20.0]))
    assert int(table["unposted_line_skip"].iloc[0]) == 1
    assert math.isnan(float(table["line"].iloc[0]))
    assert int(table["unposted_line_skip"].iloc[1]) == 0
    assert float(table["line"].iloc[1]) == pytest.approx(10.0)
    assert float(table["over_price"].iloc[1]) == pytest.approx(-110.0)
    assert float(table["under_price"].iloc[1]) == pytest.approx(-110.0)


def test_walk_forward_margin_dates_exclude_the_test_week_and_the_fit_dates() -> None:
    """The scored week and the early fit dates do not choose the margin."""
    frame = pd.DataFrame(build_rows())
    result = run_edge_study(
        frame,
        cutoff=date(2026, 1, 15),
        windows=parse_real_opener_windows("2026-01-27:2026-03-22"),
        draws=1,
        seed=164,
        synthetic=True,
        recorded_at="2026-12-03T00:00:00+00:00",
    )
    folds = result["regime_real_opener_walk_forward"]["folds"]
    assert folds
    for fold in folds:
        assert fold["test_min_date"] > fold["train_max_date"]
        for detail in fold["margin_detail_by_market"].values():
            assert detail["selection_dates"]
            assert all(day < fold["test_start"] for day in detail["selection_dates"])
            assert set(detail["selection_dates"]).isdisjoint(fold["margin_fit_dates"])
    points = result["regime_real_opener_walk_forward"]["markets"]["player_points"]
    assert points["unposted_line_skips"] == 0
    assert "margin_hit_grid_edge" in points["candidate"]


def test_empty_held_out_does_not_mark_a_grid_edge() -> None:
    """No held-out dates means no margin was chosen. The edge flag stays false."""
    empty = pd.DataFrame(
        {
            "date": pd.Series(dtype="object"),
            "y_player_points": pd.Series(dtype="float64"),
        }
    )
    detail = choose_scaled_margin(None, empty, empty, "player_points")
    assert detail["margin"] == 0.0
    assert detail["margin_chosen"] is False
    assert detail["hit_grid_edge"] is False
    assert detail["used_fallback"] is True
    assert detail["selection_dates"] == []


def test_real_results_replace_the_pending_section() -> None:
    """The real section names the private copy and keeps every market ineligible."""
    text = (Path(__file__).resolve().parents[2] / "docs" / "decisions" / "SPO-164" / "results.md").read_text()
    assert "No real-database number is in this file." not in text
    assert "private read-only copy of the history database" in text
    assert "**No market is eligible.**" in text
    assert "lined rows excluded (median line not posted)" in text
    assert "would-be picks excluded" in text
    assert "7 to 43 dates per fold" in text
    assert "0 of 39,524 rows have a non-zero who-is-out value" in text
    assert "`injury_report_missing` is non-zero on 105 of 39,524 training rows" in text
    assert "49 of 63 market-folds" in text
    assert "The 63 leaves out blocks." in text
    assert "The model MAE is 1.1336 and the last-10 mean is 1.1306" in text
    assert "Points picks go from 2,999 in the earlier run to 250 here." in text
    assert "median taken-side price is -165" in text
    assert "0 cells differed on re-export" in text
    assert "| points | 250 | 37 |" in text
    assert "| points | 250 | 37 | 52.0% [46.2%, 59.5%] | -3.6% [-14.3%, 10.3%] | 387 | 24 |" in text
