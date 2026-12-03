"""SPO-168 line-free multi-season split, on synthetic rows only.

No database. The expected MAE is the arithmetic mean of absolute errors
on the rows where the label and the last-10 mean both exist. The model
prediction checked below is the training mean of the points label, which
is 10, because the training features are constant and the leaf size is
larger than the training split.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.ml.build_dataset import (
    MULTISEASON_LINE_FREE_END,
    MULTISEASON_LINE_FREE_START,
    DatasetError,
    assert_multiseason_line_free_span,
)
from app.ml.baseline import NAIVE_COMPONENTS
from app.ml.features import features_for_target
from app.ml.labels import CATALOG_MARKETS
from app.ml.line_free import LineFreeError
from app.ml.line_free import is_denied_feature as shared_is_denied_feature
from app.ml.load import GameRecord, StatRecord
from app.ml.multiseason import (
    TEST_SEASON,
    TRAIN_SEASONS,
    VALIDATION_SEASON,
    MultiseasonError,
    _naive_window,
    assert_line_free_features,
    attach_pick_scores,
    blocked_feature_names,
    injury_coverage_by_season,
    is_denied_feature,
    line_class_for,
    line_free_feature_names,
    line_free_matrix,
    mae_vs_last10,
    run_multiseason,
    score_test_fold,
    season_label,
    season_start_year,
    split_multiseason,
)
from app.ml.retrain_multiseason import main
from app.ml.retrain_two_seasons import box_score_feature_names


def _dates(frame: pd.DataFrame) -> list[date]:
    return [date.fromisoformat(str(value)[:10]) for value in frame["date"].tolist()]


def _row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "league": "nba",
        "season_type": "regular_season",
        "info_source": "pregame",
        "bdl_player_id": 7,
        "is_home": 1,
    }
    for name in box_score_feature_names():
        row[name] = 0
    for market in CATALOG_MARKETS:
        row[f"y_{market}"] = 0
        row[f"prop_line_{market}"] = 22.5
    row["opening_spread_home"] = 999.0
    row["opening_total"] = 400.0
    row["line"] = 7.5
    row["over_odds"] = -110
    row["implied_prob"] = 0.62
    row["y_player_points"] = 10
    row.update(overrides)
    return row


def _legal_rows() -> list[dict[str, object]]:
    """Train, validation, test, plus rows that must stay out of every fold."""
    return [
        _row(season=2020, date="2021-01-15", bdl_game_id=1, y_player_double_double=0, y_player_triple_double=1),
        _row(season=2021, date="2021-10-20", bdl_game_id=2, y_player_double_double=1, y_player_triple_double=0),
        _row(season=2022, date="2022-10-20", bdl_game_id=3, y_player_double_double=0, y_player_triple_double=1),
        _row(season=2023, date="2024-04-10", bdl_game_id=4, y_player_double_double=1, y_player_triple_double=0),
        _row(season=2024, date="2024-10-22", bdl_game_id=5, y_player_points=12, pts_last_10=11, pts_last_5=11),
        _row(season=2024, date="2025-03-01", bdl_game_id=6, y_player_points=16, pts_last_10=15, pts_last_5=15),
        _row(season=2025, date="2025-11-01", bdl_game_id=7, y_player_points=20, pts_last_10=18, pts_last_5=18),
        _row(
            season=2025,
            date="2026-02-01",
            bdl_game_id=8,
            y_player_points=14,
            pts_last_10=None,
            pts_last_5=None,
        ),
        _row(season=2024, date="2025-06-08", bdl_game_id=9, season_type="playoffs"),
        _row(season=2023, date="2024-01-15", bdl_game_id=10, info_source="standin"),
        _row(season=2019, date="2020-01-10", bdl_game_id=11),
        _row(season=2025, date="2026-06-08", bdl_game_id=12, season_type="playoffs"),
    ]


def test_oct_jun_dates_map_to_the_season_label() -> None:
    assert season_label(season_start_year(date(2024, 10, 22))) == "2024-25"
    assert season_label(season_start_year(date(2025, 6, 15))) == "2024-25"
    assert season_label(season_start_year(date(2026, 1, 27))) == "2025-26"
    assert season_label(season_start_year(date(2020, 12, 22))) == "2020-21"
    assert season_label(1999) == "1999-00"
    with pytest.raises(MultiseasonError, match="outside an Oct-Jun"):
        season_start_year(date(2025, 7, 4))
    with pytest.raises(MultiseasonError, match="outside an Oct-Jun"):
        season_start_year(date(2025, 9, 30))


def test_line_class_follows_the_real_opener_windows() -> None:
    assert line_class_for(date(2026, 1, 27)) == "real_opener"
    assert line_class_for(date(2026, 3, 22)) == "real_opener"
    assert line_class_for(date(2026, 1, 26)) == "placeholder_first_seen_by_t"
    assert line_class_for(date(2026, 3, 23)) == "placeholder_first_seen_by_t"
    assert line_class_for(date(2026, 6, 3)) == "playoff_real_opener_out_of_scope"
    assert line_class_for(date(2026, 6, 13)) == "playoff_real_opener_out_of_scope"
    assert line_class_for(date(2025, 1, 15)) == "placeholder_first_seen_by_t"


def test_export_span_rejects_2026_27_and_any_other_window() -> None:
    assert assert_multiseason_line_free_span(2020, 2025) == (2020, 2025)
    assert TRAIN_SEASONS == (2020, 2021, 2022, 2023)
    assert TRAIN_SEASONS[0] == MULTISEASON_LINE_FREE_START
    assert TEST_SEASON == MULTISEASON_LINE_FREE_END == 2025
    assert VALIDATION_SEASON == 2024
    with pytest.raises(DatasetError, match="2026-27"):
        assert_multiseason_line_free_span(2020, 2026)
    with pytest.raises(DatasetError, match="2026-27"):
        assert_multiseason_line_free_span(2026, 2026)
    with pytest.raises(DatasetError, match="2020:2025"):
        assert_multiseason_line_free_span(2015, 2025)


def test_2026_27_rows_cannot_enter_any_fold() -> None:
    october = _legal_rows()
    october.append(_row(season=2026, date="2026-10-21", bdl_game_id=90))
    with pytest.raises(MultiseasonError, match="2026-27"):
        split_multiseason(pd.DataFrame(october))

    mislabeled = _legal_rows()
    mislabeled.append(_row(season=2026, date="2026-04-01", bdl_game_id=91))
    with pytest.raises(MultiseasonError, match="2026-27"):
        split_multiseason(pd.DataFrame(mislabeled))

    october_mislabeled = _legal_rows()
    october_mislabeled.append(_row(season=2025, date="2026-10-01", bdl_game_id=92))
    with pytest.raises(MultiseasonError, match="2026-27"):
        split_multiseason(pd.DataFrame(october_mislabeled))


def test_a_date_must_belong_to_the_season_on_the_row() -> None:
    rows = _legal_rows()
    rows.append(_row(season=2023, date="2024-10-22", bdl_game_id=93))
    with pytest.raises(MultiseasonError, match="2024-25"):
        split_multiseason(pd.DataFrame(rows))

    july = _legal_rows()
    july.append(_row(season=2024, date="2025-07-04", bdl_game_id=94))
    with pytest.raises(MultiseasonError, match="outside an Oct-Jun"):
        split_multiseason(pd.DataFrame(july))


def test_no_fold_trains_on_or_after_its_first_score_date() -> None:
    split = split_multiseason(pd.DataFrame(_legal_rows()))
    assert set(int(value) for value in split.train["season"]) == {2020, 2021, 2022, 2023}
    assert set(int(value) for value in split.validation["season"]) == {2024}
    assert set(int(value) for value in split.test["season"]) == {2025}
    assert max(_dates(split.train)) < min(_dates(split.validation))
    assert max(_dates(split.train)) < min(_dates(split.test))
    assert max(_dates(split.validation)) < min(_dates(split.test))
    for fold in split.folds():
        assert max(_dates(fold.train)) < min(_dates(fold.score))
        assert list(fold.train["season"]) == list(split.train["season"])
    assert set(int(value) for value in split.excluded_not_regular["bdl_game_id"]) == {9, 12}
    assert set(int(value) for value in split.excluded_not_pregame["bdl_game_id"]) == {10}
    assert set(int(value) for value in split.ignored_before_window["bdl_game_id"]) == {11}
    assert 12 not in set(int(value) for value in split.test["bdl_game_id"])
    assert 10 not in set(int(value) for value in split.train["bdl_game_id"])
    assert date(2026, 6, 8) not in _dates(split.test)


def test_prop_and_odds_values_do_not_enter_the_matrix() -> None:
    assert blocked_feature_names(line_free_feature_names()) == ()
    assert_line_free_features(line_free_feature_names())
    row = {name: 0.0 for name in line_free_feature_names() if name != "player_injury_p_out"}
    row["is_home"] = 1.0
    row["opening_spread_home"] = 999.0
    row["prop_line_player_points"] = 22.5
    row["line"] = 7.5
    row["over_odds"] = -110.0
    row["implied_prob"] = 0.62
    frame = pd.DataFrame([row])
    array, names = line_free_matrix(frame)
    assert names == line_free_feature_names()
    assert "opening_spread_home" not in names
    assert "prop_line_player_points" not in names
    finite = [float(value) for value in array[np.isfinite(array)].tolist()]
    for poison in (999.0, 22.5, 7.5, -110.0, 0.62):
        assert poison not in finite
    blocked = line_free_feature_names() + ("prop_line_player_points",)
    with pytest.raises(LineFreeError, match="prop_line_player_points"):
        line_free_matrix(frame, names=blocked)
    with pytest.raises(LineFreeError, match="opening_total"):
        line_free_matrix(frame, names=("is_home", "opening_total"))
    with pytest.raises(LineFreeError, match="home_score"):
        line_free_matrix(frame, names=("is_home", "home_score"))


def test_mae_vs_last10_uses_the_paired_rows_only() -> None:
    records = [
        {"market": "player_points", "actual": 12, "predicted": 11, "naive_last10": 10, "last10_pregame": True},
        {"market": "player_points", "actual": 8, "predicted": 11, "naive_last10": 9, "last10_pregame": True},
        {"market": "player_points", "actual": 5, "predicted": 11, "naive_last10": None},
        {"market": "player_rebounds", "actual": 4, "predicted": 4, "naive_last10": 6, "last10_pregame": True},
        {"market": "player_double_double", "actual": 1, "predicted": 0.5, "naive_last10": 0.2},
    ]
    scored = mae_vs_last10(records)
    assert scored["player_points"] == {
        "mae": 2.0,
        "naive_last10_mae": 1.5,
        "row_count": 2,
        "last5_fallback_row_count": 0,
    }
    assert scored["player_rebounds"] == {
        "mae": 0.0,
        "naive_last10_mae": 2.0,
        "row_count": 1,
        "last5_fallback_row_count": 0,
    }
    assert "player_double_double" not in scored
    assert scored["player_assists"]["row_count"] == 0
    assert scored["player_assists"]["mae"] is None


def test_injury_coverage_is_the_share_of_rows_with_a_value() -> None:
    frame = pd.DataFrame(
        {
            "season": [2020, 2020, 2024],
            "rot_out_n": [2, None, None],
        }
    )
    coverage = injury_coverage_by_season(frame)
    assert coverage[0]["season_label"] == "2020-21"
    assert coverage[0]["rows"] == 2
    assert coverage[0]["rows_with_injury_value"] == 1
    assert coverage[0]["share"] == 0.5
    assert coverage[1]["season_label"] == "2024-25"
    assert coverage[1]["share"] == 0.0


def test_default_pick_call_site_scores_groups_apart() -> None:
    scored_default = attach_pick_scores(
        [
            {
                "market": "player_points",
                "line_class": "placeholder_first_seen_by_t",
                "fold": "validation",
                "date": "2024-10-22",
                "bdl_game_id": 5,
                "bdl_player_id": 7,
                "predicted": 10,
                "evaluation_line": 12,
                "actual": 14,
                "book_quotes": [{"line": 12.0, "over": -110, "under": -110}],
            },
            {
                "market": "player_points",
                "line_class": "real_opener",
                "fold": "test",
                "date": "2026-02-01",
                "bdl_game_id": 8,
                "bdl_player_id": 7,
                "predicted": 10,
                "evaluation_line": 9,
                "actual": 11,
                "book_quotes": [{"line": 9.0, "over": -110, "under": -110}],
            },
        ]
    )
    assert scored_default["scorer"] == "spo164_edge_vs_line"
    groups = scored_default["groups"]
    assert isinstance(groups, dict)
    assert groups["real_opener"]["row_count"] == 1
    assert groups["placeholder_first_seen_by_t"]["row_count"] == 1
    assert "hit_rate" not in scored_default
    assert "roi" not in scored_default
    real_points = groups["real_opener"]["markets"]["player_points"]
    placeholder_points = groups["placeholder_first_seen_by_t"]["markets"]["player_points"]
    assert real_points["margin"] == placeholder_points["margin"]
    assert placeholder_points["test_rows"] == 0
    assert real_points["test_rows"] == 1

    seen: list[list[str]] = []

    def evaluator(records: list[dict[str, object]]) -> dict[str, object]:
        seen.append([str(row["line_class"]) for row in records])
        return {"status": "called"}

    called = attach_pick_scores(
        [
            {"market": "player_points", "line_class": "real_opener", "bdl_game_id": 8},
            {
                "market": "player_points",
                "line_class": "placeholder_first_seen_by_t",
                "bdl_game_id": 7,
            },
        ],
        evaluator,
    )
    assert seen == [["real_opener"], ["placeholder_first_seen_by_t"]]
    scored = called["groups"]
    assert isinstance(scored, dict)
    assert scored["real_opener"]["status"] == "called"
    assert scored["placeholder_first_seen_by_t"]["status"] == "called"
    assert "hit_rate" not in json.dumps(called)


def test_trainer_writes_predictions_mae_and_redacted_provenance(tmp_path: Path) -> None:
    frame = pd.DataFrame(_legal_rows())
    command = (
        "DATABASE_URL=postgresql://reader:s3cret@db.example.com/nba "
        "python -m app.ml.retrain_multiseason"
    )
    result = run_multiseason(
        frame,
        command=command,
        code_version="postgresql://reader:s3cret@db.example.com/nba",
    )
    provenance = result["provenance"]
    text = json.dumps(result)
    assert "s3cret" not in text
    assert "db.example.com" in text
    assert provenance["ran_against_database"] is False
    assert provenance["real_data"] == "PENDING"
    assert provenance["hyperparameters_searched"] is False
    assert provenance["pick_metrics_computed"] is True
    assert provenance["pick_scores"]["scorer"] == "spo164_edge_vs_line"
    assert "hit_rate" not in provenance["features"]
    groups = provenance["pick_scores"]["groups"]
    assert groups["real_opener"]["row_count"] == 1
    assert groups["placeholder_first_seen_by_t"]["row_count"] == 3
    for name in provenance["features"]:
        assert not str(name).startswith("prop_line_")
        assert not str(name).startswith("opening_")
    assert "opening_spread_home" not in provenance["features_actually_fit"]
    dropped = set(provenance["features_dropped_all_missing_in_train"])
    assert "rot_out_n" in dropped
    assert "player_injury_p_out" in dropped
    assert "pts_last_10" not in dropped
    points = [
        row
        for row in result["predictions"]
        if row["market"] == "player_points" and row["fold"] == "validation"
    ]
    assert [row["predicted"] for row in points] == [10.0, 10.0]
    assert [row["naive_window"] for row in points] == ["last10", "last10"]
    assert [row["evaluation_line"] for row in points] == [22.5, 22.5]
    assert all(row["line_is_feature"] is False for row in result["predictions"])
    validation_mae = provenance["mae_vs_last10"]["validation"]["player_points"]
    test_mae = provenance["mae_vs_last10"]["test"]["player_points"]
    assert validation_mae == {
        "mae": 4.0,
        "naive_last10_mae": 1.0,
        "row_count": 2,
        "last5_fallback_row_count": 0,
    }
    assert test_mae == {
        "mae": 10.0,
        "naive_last10_mae": 2.0,
        "row_count": 1,
        "last5_fallback_row_count": 0,
    }
    assert provenance["line_class_counts"]["test"] == {
        "placeholder_first_seen_by_t": 1,
        "real_opener": 1,
    }
    assert provenance["line_class_counts"]["validation"] == {"placeholder_first_seen_by_t": 2}
    assert all(block["share"] == 0.0 for block in provenance["injury_coverage_by_season"])

    dataset = tmp_path / "rows.json"
    predictions = tmp_path / "predictions.json"
    provenance_path = tmp_path / "provenance.json"
    dataset.write_text(json.dumps(_legal_rows()), encoding="utf-8")
    main(
        [
            "--dataset",
            str(dataset),
            "--predictions",
            str(predictions),
            "--provenance",
            str(provenance_path),
            "--code-version",
            "postgresql://reader:s3cret@db.example.com/nba",
        ]
    )
    written_predictions = json.loads(predictions.read_text(encoding="utf-8"))
    written_provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
    written_text = predictions.read_text(encoding="utf-8") + provenance_path.read_text(encoding="utf-8")
    assert "s3cret" not in written_text
    assert "db.example.com" in written_text
    assert written_provenance["mae_vs_last10"]["validation"]["player_points"]["mae"] == 4.0
    assert written_predictions["predictions"][0]["line_is_feature"] is False
    assert {row["fold"] for row in written_predictions["predictions"]} == {"validation", "test"}


def test_trainer_does_not_open_a_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def opened(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("database opened")

    monkeypatch.setattr("app.ml.load.connect_readonly", opened)
    import asyncpg

    monkeypatch.setattr(asyncpg, "connect", opened)
    dataset = tmp_path / "rows.json"
    dataset.write_text(json.dumps(_legal_rows()), encoding="utf-8")
    main(
        [
            "--dataset",
            str(dataset),
            "--predictions",
            str(tmp_path / "predictions.json"),
            "--provenance",
            str(tmp_path / "provenance.json"),
        ]
    )


def test_module_cli_writes_the_same_mae(tmp_path: Path) -> None:
    dataset = tmp_path / "rows.json"
    predictions = tmp_path / "predictions.json"
    provenance = tmp_path / "provenance.json"
    dataset.write_text(json.dumps(_legal_rows()), encoding="utf-8")
    env = os.environ.copy()
    # This subprocess reads a JSON file and does not open a database.
    # The empty value stops a stray load of a remote host from the repo env file.
    env["DATABASE_URL"] = ""
    env.pop("ML_DATABASE_URL", None)
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.ml.retrain_multiseason",
            "--dataset",
            str(dataset),
            "--predictions",
            str(predictions),
            "--provenance",
            str(provenance),
        ],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(provenance.read_text(encoding="utf-8"))
    assert payload["mae_vs_last10"]["test"]["player_points"]["row_count"] == 1
    assert payload["ran_against_database"] is False


def test_july_2021_finals_are_playoffs_and_july_2022_still_raises() -> None:
    """2021-07-20 is 2020-21 and is dropped as a playoff. 2022-07-04 raises."""
    assert season_start_year(date(2021, 7, 20)) == 2020
    assert season_start_year(date(2021, 7, 31)) == 2020
    rows = _legal_rows()
    rows.append(_row(season=2020, date="2021-07-20", bdl_game_id=70, season_type="playoffs"))
    split = split_multiseason(pd.DataFrame(rows))
    excluded = {int(value) for value in split.excluded_not_regular["bdl_game_id"].tolist()}
    assert 70 in excluded
    assert 70 not in {int(value) for value in split.train["bdl_game_id"].tolist()}

    later = _legal_rows()
    later.append(_row(season=2021, date="2022-07-04", bdl_game_id=96, season_type="playoffs"))
    with pytest.raises(MultiseasonError, match="outside an Oct-Jun"):
        split_multiseason(pd.DataFrame(later))

    labeled_regular = _legal_rows()
    labeled_regular.append(
        _row(season=2020, date="2021-07-20", bdl_game_id=71, season_type="regular_season")
    )
    with pytest.raises(MultiseasonError, match="regular-season window"):
        split_multiseason(pd.DataFrame(labeled_regular))


def test_pre_2020_bubble_dates_are_ignored_before_the_calendar() -> None:
    """A 2019 row dated 2020-08 or 2020-10 is ignored, not mapped and not fatal."""
    rows = _legal_rows()
    rows.append(_row(season=2019, date="2020-08-15", bdl_game_id=80, season_type="playoffs"))
    rows.append(_row(season=2019, date="2020-10-11", bdl_game_id=81))
    split = split_multiseason(pd.DataFrame(rows))
    ignored = {int(value) for value in split.ignored_before_window["bdl_game_id"].tolist()}
    assert {11, 80, 81} <= ignored
    trained = {int(value) for value in split.train["bdl_game_id"].tolist()}
    assert ignored.isdisjoint(trained)


def test_only_the_nba_league_is_accepted() -> None:
    """A wnba row and a missing league raise. They do not enter the train fold."""
    wnba = _legal_rows()
    wnba.append(_row(league="wnba", season=2023, date="2024-04-10", bdl_game_id=40))
    with pytest.raises(MultiseasonError, match="nba"):
        split_multiseason(pd.DataFrame(wnba))
    missing = _legal_rows()
    missing[0]["league"] = None
    with pytest.raises(MultiseasonError, match="nba"):
        split_multiseason(pd.DataFrame(missing))
    with pytest.raises(MultiseasonError, match="nba"):
        split_multiseason(pd.DataFrame(_legal_rows()), league="wnba")


def test_union_deny_list_blocks_each_odds_like_name() -> None:
    """Each odds-like name is denied, including mixed case.

    ``home_score`` is the final score of the current game. It is not a
    lagged box-score stat, so it stays denied.
    """
    names = (
        "prop_over_odds_player_points",
        "prop_under_odds_player_points",
        "prop_milestone_odds_player_points",
        "team_implied_moneyline",
        "opp_implied_moneyline",
        "vig",
        "VIG",
        "ClosingLine",
        "CLOSINGLINE",
        "Closingline",
        "ClosingMinutes",
        "ClosingTotal",
        "closingSpread",
        "openingSpread",
        "n_books",
        "books",
        "book",
        "book_count",
        "over_price",
        "consensus",
        "consensus_line",
        "alt_line",
        "prop_foo",
        "some_price",
        "american_price",
        "spread",
        "total",
        "implied_total",
        "line_foo",
        "line",
        "LINE",
        "closing_spread",
        "closing_total",
        "closing_spread_home",
        "price",
        "Price",
        "Opening_Total",
        "opening_spread",
        "opening_moneyline",
        "custom_odds",
        "player_points_odds",
        "home_score",
    )
    assert is_denied_feature is shared_is_denied_feature
    for name in names:
        assert is_denied_feature(name) is shared_is_denied_feature(name) is True
        with pytest.raises(LineFreeError, match="not line-free"):
            line_free_matrix(pd.DataFrame(_legal_rows()), names=("is_home", name))
    assert is_denied_feature("vigorous") is shared_is_denied_feature("vigorous") is False
    assert blocked_feature_names(line_free_feature_names()) == ()


def test_failing_validation_gate_never_scores_the_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """When every comparable market is worse than last-10, the test is not scored."""
    rows = _legal_rows()
    components = ("pts", "reb", "ast", "fg3m", "stl", "blk")
    for row in rows:
        if row["bdl_game_id"] not in (5, 6):
            continue
        for stat in components:
            row[f"{stat}_last_10"] = 8
            row[f"{stat}_last_5"] = 8
        for market, stats in NAIVE_COMPONENTS.items():
            row[f"y_{market}"] = 8 * len(stats)
    calls: list[str] = []
    real = score_test_fold

    def wrapped(split, fitted, names):  # type: ignore[no-untyped-def]
        calls.append("test")
        return real(split, fitted, names)

    monkeypatch.setattr("app.ml.multiseason.score_test_fold", wrapped)
    result = run_multiseason(pd.DataFrame(rows))
    assert result["provenance"]["validation_stop_gate"]["failed"] is True
    assert result["provenance"]["test_scored"] is False
    assert calls == []
    assert [row for row in result["predictions"] if row["fold"] == "test"] == []


def _form_stat(game_id: int, game_date: date, pts: int) -> StatRecord:
    """One played game for the last-10 shift check. The id is synthetic."""
    return StatRecord(
        league="nba",
        bdl_game_id=game_id,
        bdl_player_id=7,
        bdl_team_id=1,
        season=2023,
        game_date=game_date,
        dnp=False,
        seconds_played=100,
        pts=pts,
        reb=1,
        ast=1,
        fg3m=1,
        stl=1,
        blk=1,
    )


def test_last5_fallback_is_not_the_pregame_last10() -> None:
    """A shifted last-5 fallback is scored, and the window label is last5.

    Seven earlier games score 10. Last-10 is empty because the played
    window is shorter than 10. Last-5 is 10, and the current game (30) is
    not inside it. That row is one validation points row. The other
    validation points row still uses last-10, so the fallback count is 1.
    """
    history = [_form_stat(index, date(2024, 1, index), 10) for index in range(1, 8)]
    target = _form_stat(20, date(2024, 1, 20), 30)
    game = GameRecord(
        league="nba",
        bdl_game_id=20,
        season=2023,
        game_date=date(2024, 1, 20),
        datetime_utc=None,
        season_type="regular_season",
        home_team_id=1,
    )
    built = features_for_target(history + [target], target, game)
    assert built["pts_last_10"] is None
    assert built["pts_last_5"] == 10.0
    rows = _legal_rows()
    for row in rows:
        if row["bdl_game_id"] != 5:
            continue
        row["pts_last_10"] = built["pts_last_10"]
        row["pts_last_5"] = built["pts_last_5"]
    result = run_multiseason(pd.DataFrame(rows))
    points = [
        row
        for row in result["predictions"]
        if row["market"] == "player_points" and row["bdl_game_id"] == 5
    ]
    assert len(points) == 1
    assert points[0]["naive_window"] == "last5"
    assert points[0]["naive_last10"] == 10.0
    assert points[0]["last10_pregame"] is False
    block = result["provenance"]["mae_vs_last10"]["validation"]["player_points"]
    assert block["last5_fallback_row_count"] == 1
    assert block["row_count"] == 2
    other = [
        row
        for row in result["predictions"]
        if row["market"] == "player_points" and row["bdl_game_id"] == 6
    ]
    assert other[0]["naive_window"] == "last10"
    assert other[0]["last10_pregame"] is True


def test_unshifted_last5_still_raises() -> None:
    """A last-5 number that is not the shifted window still raises.

    The column is the earlier-games mean, 8. The stored baseline is the
    current game's points, 30. That pair is leakage. The last-5 shift
    check has to reject it.
    """
    with pytest.raises(MultiseasonError, match="shifted pre-game"):
        mae_vs_last10(
            [
                {
                    "market": "player_points",
                    "actual": 30,
                    "predicted": 10,
                    "naive_last10": 30,
                    "naive_window": "last5",
                    "last10_pregame": False,
                    "pts_last_10": None,
                    "pts_last_5": 8.0,
                }
            ]
        )


def test_naive_window_checks_last10_before_last5() -> None:
    """``_naive_window`` reads last-10 before last-5.

    Both columns are filled, so the label is ``last10``. Swapping the two
    checks in the function source would put the last-5 call first.
    """
    source = inspect.getsource(_naive_window)
    assert source.index("_shifted_last10") < source.index("_shifted_last5")
    assert _naive_window({"pts_last_10": 12.0, "pts_last_5": 8.0}, "player_points") == "last10"


def test_both_empty_windows_are_left_out_of_both_means() -> None:
    """A row with no last-10 and no last-5 is not in either mean.

    The paired row is the only one in the MAE. Filling the empty baseline
    with zero would change both numbers.
    """
    scored = mae_vs_last10(
        [
            {
                "market": "player_points",
                "actual": 14,
                "predicted": 10,
                "naive_last10": None,
                "naive_window": None,
                "last10_pregame": False,
                "pts_last_10": None,
                "pts_last_5": None,
            },
            {
                "market": "player_points",
                "actual": 12,
                "predicted": 11,
                "naive_last10": 10,
                "naive_window": "last10",
                "last10_pregame": True,
            },
        ]
    )
    assert scored["player_points"] == {
        "mae": 1.0,
        "naive_last10_mae": 2.0,
        "row_count": 1,
        "last5_fallback_row_count": 0,
    }


def test_mae_vs_last10_uses_a_window_that_excludes_the_current_game() -> None:
    """The last-10 mean is earlier games only. The current game is not inside it.

    Ten earlier games score 10. A same-day game that scores 99, and the
    target game that scores 30, stay out. ``mae_vs_last10`` then sees 10,
    so its baseline error is 20. If the window included the current date,
    the mean would not be 10 and this assertion would fail.
    """
    history = [_form_stat(index, date(2024, 1, index), 10) for index in range(1, 11)]
    history.append(_form_stat(11, date(2024, 1, 20), 99))
    target = _form_stat(12, date(2024, 1, 20), 30)
    game = GameRecord(
        league="nba",
        bdl_game_id=12,
        season=2023,
        game_date=date(2024, 1, 20),
        datetime_utc=None,
        season_type="regular_season",
        home_team_id=1,
    )
    built = features_for_target(history + [target], target, game)
    assert built["pts_last_10"] == 10.0
    scored = mae_vs_last10(
        [
            {
                "market": "player_points",
                "actual": 30,
                "predicted": 10,
                "naive_last10": built["pts_last_10"],
                "last10_pregame": True,
            }
        ]
    )
    assert scored["player_points"]["naive_last10_mae"] == 20.0
    assert scored["player_points"]["row_count"] == 1
    with pytest.raises(MultiseasonError, match="shifted pre-game"):
        mae_vs_last10(
            [
                {
                    "market": "player_points",
                    "actual": 14,
                    "predicted": 10,
                    "naive_last10": 14,
                }
            ]
        )
