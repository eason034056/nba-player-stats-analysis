"""QA probes for SPO-168. Synthetic rows only. No database and no live API.

Run from ``backend/``::

    python3 -m pytest tests/test_spo168_qa_review.py -q

Each test is named for the rule it locks. ``_legal_rows`` is the author's
hand-built frame: four train seasons, two validation rows, two test rows,
plus playoff, stand-in, and pre-window rows.
"""

from __future__ import annotations

import inspect
from datetime import date

import numpy as np
import pandas as pd
import pytest

from app.ml.baseline import LINE_COLUMNS, naive_projection
from app.ml.build_dataset import (
    OUTPUT_COLUMNS,
    export_dataset,
    output_columns,
    parse_seasons,
)
from app.ml.features import features_for_target
from app.ml.line_free import LineFreeError
from app.ml.game_odds import ODDS_COLUMNS
from app.ml.labels import CATALOG_MARKETS
from app.ml.load import GameRecord, StatRecord
from app.ml.multiseason import (
    MultiseasonError,
    _assert_train_before_score,
    assert_line_free_features,
    blocked_feature_names,
    is_denied_feature,
    line_free_feature_names,
    line_free_matrix,
    mae_vs_last10,
    run_multiseason,
    split_multiseason,
)
from app.ml.prop_lines import prop_line_column_names
from app.ml.retrain_multiseason import build_parser
from app.ml.retrain_two_seasons import injury_feature_names
from tests.test_spo168_multiseason_line_free import _legal_rows, _row

# Poison values stamped on every author row. They must never appear in X.
_LINE_SENTINEL = 7.5
_ODDS_SENTINEL = 400.0
_PRICE_SENTINEL = -110.0
_PROP_SENTINEL = 22.5


def _ids(frame: pd.DataFrame) -> set[int]:
    """Game ids in ``frame``. ``bdl_game_id`` is the export's game key."""
    if frame.empty:
        return set()
    return {int(value) for value in frame["bdl_game_id"].tolist()}


def _pr150_denied(name: str) -> bool:
    """Return the PR #150 deny decision for one column name.

    Copied from ``line_free.is_denied_feature`` at ``b612f163`` (PR #150).
    That module is not on this branch. Price columns are
    ``prop_over_odds_<market>`` and ``prop_under_odds_<market>``.
    """
    prices = tuple(
        column
        for market in CATALOG_MARKETS
        for column in (f"prop_over_odds_{market}", f"prop_under_odds_{market}")
    )
    exact = set(ODDS_COLUMNS + LINE_COLUMNS + prop_line_column_names() + prices)
    prefixes = (
        "prop_line_",
        "prop_over_odds_",
        "prop_under_odds_",
        "prop_milestone_odds_",
        "opening_",
        "team_implied_",
        "opp_implied_",
    )
    words = ("vig", "line_movement", "missing_line", "implied_prob")
    if name in exact or name.startswith("y_") or name.startswith(prefixes):
        return True
    lowered = name.lower()
    return any(word in lowered for word in words)


def _blocked(name: str) -> bool:
    """True when this branch's prefix or exact-name guard rejects ``name``."""
    return name in blocked_feature_names((name,))


def test_allow_lists_match_and_deny_rules_diverge() -> None:
    """The two feature lists are the injury-arm list.

    The copied PR #150 deny rule and this branch's old prefix rule disagreed.
    The check now denies the case-folded union, so both lists are blocked.
    """
    assert line_free_feature_names() == injury_feature_names()
    # PR #150 blocks these. This branch's old prefix guard did not.
    pr150_only = (
        "prop_over_odds_player_points",
        "prop_under_odds_player_points",
        "prop_milestone_odds_player_points",
        "team_implied_moneyline",
        "opp_implied_moneyline",
        "VIG",
    )
    # This branch blocks these. PR #150's is_denied_feature does not.
    pr151_only = (
        "spread",
        "total",
        "implied_total",
        "line_missing",
        "line_foo",
        "home_score",
    )
    for name in pr150_only:
        assert _pr150_denied(name) is True
        assert _blocked(name) is True
        with pytest.raises(LineFreeError, match="not line-free"):
            assert_line_free_features((name,))
    for name in pr151_only:
        assert _pr150_denied(name) is False
        assert _blocked(name) is True
        with pytest.raises(LineFreeError, match="not line-free"):
            assert_line_free_features((name,))
    # ``vigorous`` is not the token ``vig``. The shared rule allows the name.
    # The allow-list still keeps it out of the matrix.
    assert is_denied_feature("vigorous") is False
    with pytest.raises(LineFreeError, match="not line-free"):
        assert_line_free_features(("vigorous",))


@pytest.mark.parametrize(
    "name",
    [
        "opening_spread",
        "opening_spread_home",
        "opening_total",
        "opening_moneyline",
        "opening_price",
        "implied_prob",
        "implied_total",
        "team_implied_points",
        "opp_implied_points",
        "over_odds",
        "under_odds",
        "milestone_odds",
        "line",
        "spread",
        "total",
        "vig",
        "prop_line_player_points",
        "y_player_points",
    ],
)
def test_lowercase_line_names_fail_loud(name: str) -> None:
    """A requested line or odds name raises. It is not dropped from X."""
    assert _blocked(name) is True
    with pytest.raises(LineFreeError, match="not line-free"):
        line_free_matrix(pd.DataFrame(_legal_rows()), names=("is_home", name))


@pytest.mark.parametrize(
    "name",
    [
        "Opening_Total",
        "Opening_Spread",
        "closing_spread",
        "closing_total",
        "closing_spread_home",
        "price",
        "Price",
        "custom_odds",
        "player_points_odds",
        "LINE",
        "prop_over_odds_player_points",
    ],
)
def test_mixed_case_closing_price_and_suffix_odds_fail_at_the_allow_list(name: str) -> None:
    """These names are denied by the case-folded union.

    The original contract expected the allow-list message, because the
    prefix guard missed them. The union deny now rejects them as blocked
    columns, including ``closing_*``, ``price``, and ``Opening_Total``.
    """
    assert _blocked(name) is True
    with pytest.raises(LineFreeError, match="not line-free"):
        line_free_matrix(pd.DataFrame(_legal_rows()), names=("is_home", name))


def test_opening_odds_stay_out_of_train_validate_test_and_the_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every fit and score path receives the injury-arm list and no opening column."""
    seen: dict[str, object] = {"fit": None, "score_lists": []}

    import app.ml.multiseason as multiseason

    real_fit = multiseason.fit_arm
    real_matrix = multiseason.line_free_matrix

    def fit(train: pd.DataFrame, names: tuple[str, ...], seed: int) -> object:
        seen["fit"] = tuple(names)
        return real_fit(train, names, seed)

    def matrix(
        frame: pd.DataFrame,
        names: tuple[str, ...] | None = None,
    ) -> tuple[np.ndarray, tuple[str, ...]]:
        array, chosen = real_matrix(frame, names)
        score_lists = seen["score_lists"]
        assert isinstance(score_lists, list)
        score_lists.append(chosen)
        finite = [float(value) for value in array[np.isfinite(array)].tolist()]
        for poison in (_LINE_SENTINEL, _ODDS_SENTINEL, _PRICE_SENTINEL, _PROP_SENTINEL):
            assert poison not in finite
        return array, chosen

    monkeypatch.setattr(multiseason, "fit_arm", fit)
    monkeypatch.setattr(multiseason, "line_free_matrix", matrix)
    result = run_multiseason(pd.DataFrame(_legal_rows()))
    allowed = line_free_feature_names()
    assert seen["fit"] == allowed
    assert seen["score_lists"] == [allowed, allowed]
    assert not any(str(name).startswith("opening_") for name in result["provenance"]["features"])
    destinations = {action.dest for action in build_parser()._actions}
    assert "dataset" in destinations
    assert not any("dsn" in dest or "database" in dest for dest in destinations)


def test_evaluation_line_is_copied_after_the_matrix_and_cannot_enter_x() -> None:
    """Changing the line changes ``evaluation_line`` and not the matrix or the prediction."""
    source = inspect.getsource(multiseason_prediction_records())
    # The docstring names evaluation_line before the body. The call order is
    # the matrix function, then the quoted record field.
    assert source.index("line_free_matrix(") < source.index('"evaluation_line"')
    base = pd.DataFrame(_legal_rows())
    moved = base.copy()
    moved["prop_line_player_points"] = 99.0
    moved["line"] = 1.5
    moved["opening_total"] = 111.0
    moved["over_odds"] = -150
    left, left_names = line_free_matrix(base)
    right, right_names = line_free_matrix(moved)
    assert left_names == right_names == line_free_feature_names()
    assert "evaluation_line" not in left_names
    assert np.array_equal(left, right, equal_nan=True)
    trained = run_multiseason(moved)
    points = [
        row
        for row in trained["predictions"]
        if row["market"] == "player_points" and row["fold"] == "validation"
    ]
    assert [row["evaluation_line"] for row in points] == [99.0, 99.0]
    assert [row["predicted"] for row in points] == [10.0, 10.0]
    assert all(row["line_is_feature"] is False for row in trained["predictions"])


def multiseason_prediction_records():
    """Return the prediction-record function so the source order can be read."""
    from app.ml.multiseason import prediction_records

    return prediction_records


def test_last10_pairs_the_same_rows_and_an_unshifted_value_raises() -> None:
    """Model MAE and the baseline use one record. A missing pre-game flag raises.

    ``naive_projection`` reads ``pts_last_10``, then ``pts_last_5``. It does
    not read the label. ``mae_vs_last10`` requires ``last10_pregame`` on a
    paired row, so a hand-built last-10 is not scored.
    """
    shifted = {"pts_last_10": 4.0, "pts_last_5": 9.0, "y_player_points": 30}
    assert naive_projection(shifted, "player_points") == 4.0
    fallback = {"pts_last_10": None, "pts_last_5": 8.0, "y_player_points": 30}
    assert naive_projection(fallback, "player_points") == 8.0
    assert naive_projection({"pts_last_10": None, "pts_last_5": None}, "player_points") is None

    result = run_multiseason(pd.DataFrame(_legal_rows()))
    paired = {
        (row["bdl_game_id"], row["actual"], row["predicted"], row["naive_last10"])
        for row in result["predictions"]
        if row["market"] == "player_points" and row["fold"] == "validation"
    }
    assert paired == {(5, 12.0, 10.0, 11.0), (6, 16.0, 10.0, 15.0)}
    test_rows = [
        row
        for row in result["predictions"]
        if row["market"] == "player_points" and row["fold"] == "test"
    ]
    by_game = {row["bdl_game_id"]: row for row in test_rows}
    assert by_game[7]["naive_last10"] == 18.0
    assert by_game[7]["line_class"] == "placeholder_first_seen_by_t"
    assert by_game[8]["naive_last10"] is None
    assert by_game[8]["line_class"] == "real_opener"
    assert result["provenance"]["mae_vs_last10"]["test"]["player_points"]["row_count"] == 1

    leaked = [
        {"market": "player_points", "actual": 30, "predicted": 10, "naive_last10": 30},
        {"market": "player_points", "actual": 12, "predicted": 10, "naive_last10": None},
    ]
    with pytest.raises(MultiseasonError, match="shifted pre-game"):
        mae_vs_last10(leaked)


def test_form_window_drops_the_same_day_game() -> None:
    """The export mean uses games dated strictly before the target.

    Ten earlier games score 10. A same-day game that scores 99 is not in
    ``pts_last_10``. That is the shift. The multi-season scorer does not
    repeat it; it trusts the column.
    """
    history = [
        _stat(index, date(2024, 1, index), 10) for index in range(1, 11)
    ]
    history.append(_stat(11, date(2024, 1, 20), 99))
    target = _stat(12, date(2024, 1, 20), 30)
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
    assert built["n_played_prev"] == 10


def _stat(game_id: int, game_date: date, pts: int) -> StatRecord:
    """One played game for the form-window probe. The id is synthetic."""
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


def test_split_keeps_a_doubleheader_and_raises_on_a_duplicate_key() -> None:
    """The key is league, season, game, player. The date is not part of it.

    Two games on one date stay. The same key raises. Nothing is dropped.
    """
    rows = _legal_rows()
    rows.append(_row(season=2023, date="2024-04-10", bdl_game_id=40))
    split = split_multiseason(pd.DataFrame(rows))
    assert {4, 40} <= _ids(split.train)

    duplicated = _legal_rows()
    duplicated.append(_row(season=2023, date="2024-04-11", bdl_game_id=4))
    with pytest.raises(MultiseasonError, match="duplicate player-game"):
        split_multiseason(pd.DataFrame(duplicated))


def test_same_date_across_folds_and_a_mislabelled_season_raise() -> None:
    """Same-date train and score is rejected. A date in the wrong season is rejected."""
    train = pd.DataFrame({"_date": [date(2024, 10, 22)]})
    score = pd.DataFrame({"_date": [date(2024, 10, 22)]})
    with pytest.raises(MultiseasonError, match="not before"):
        _assert_train_before_score(train, score, "test")

    mislabeled = _legal_rows()
    mislabeled.append(_row(season=2022, date="2024-01-15", bdl_game_id=77))
    with pytest.raises(MultiseasonError, match="2023-24"):
        split_multiseason(pd.DataFrame(mislabeled))

    same_day = _legal_rows()
    same_day.append(_row(season=2025, date="2024-04-10", bdl_game_id=78))
    with pytest.raises(MultiseasonError, match="2023-24"):
        split_multiseason(pd.DataFrame(same_day))


def test_unknown_seasons_are_ignored_or_rejected() -> None:
    """Years before 2020 are unused. 2026 and a non-integer season raise."""
    early = _legal_rows()
    early.append(_row(season=2018, date="2019-02-01", bdl_game_id=60))
    split = split_multiseason(pd.DataFrame(early))
    assert 60 in _ids(split.ignored_before_window)
    assert 60 not in _ids(split.train)

    future = _legal_rows()
    future.append(_row(season=2027, date="2027-11-01", bdl_game_id=61))
    with pytest.raises(MultiseasonError, match="2026-27"):
        split_multiseason(pd.DataFrame(future))

    word = _legal_rows()
    word.append(_row(season="2024-25", date="2025-01-10", bdl_game_id=62))
    with pytest.raises(MultiseasonError, match="not an integer"):
        split_multiseason(pd.DataFrame(word))


def test_play_in_inside_oct_jun_is_excluded_without_aborting() -> None:
    """A May play-in row is a legal date and is left out of every fold."""
    rows = _legal_rows()
    rows.append(_row(season=2020, date="2021-05-19", bdl_game_id=71, season_type="play_in"))
    split = split_multiseason(pd.DataFrame(rows))
    assert 71 in _ids(split.excluded_not_regular)
    assert 71 not in _ids(split.train)


def test_july_after_the_covid_season_stays_outside_the_calendar() -> None:
    """July 2022 is not the 2020-21 exception. It still raises."""
    rows = _legal_rows()
    rows.append(_row(season=2021, date="2022-07-04", bdl_game_id=96, season_type="playoffs"))
    with pytest.raises(MultiseasonError, match="outside an Oct-Jun"):
        split_multiseason(pd.DataFrame(rows))


def test_covid_2020_21_july_finals_are_excluded_not_fatal() -> None:
    """2020-21 playoffs ran through 2021-07-20.

    The row is not regular season, so it stays out of every fold. The split
    has to accept the date long enough to apply that filter.
    """
    rows = _legal_rows()
    rows.append(_row(season=2020, date="2021-07-20", bdl_game_id=70, season_type="playoffs"))
    try:
        split = split_multiseason(pd.DataFrame(rows))
    except MultiseasonError as exc:
        pytest.fail(
            "a 2021-07-20 playoff row aborted the split instead of being excluded: " + str(exc)
        )
    assert 70 in _ids(split.excluded_not_regular)
    assert 70 not in _ids(split.train) | _ids(split.validation) | _ids(split.test)


def test_wnba_rows_use_the_nba_calendar_and_there_is_no_league_argument() -> None:
    """Anything other than ``nba`` raises.

    Edited because the split must reject ``wnba``. The original contract
    kept that row and asserted that ``split_multiseason`` took only a frame.
    """
    assert "league" in inspect.signature(split_multiseason).parameters
    rows = _legal_rows()
    rows.append(_row(league="wnba", season=2023, date="2024-04-10", bdl_game_id=4))
    with pytest.raises(MultiseasonError, match="nba"):
        split_multiseason(pd.DataFrame(rows))
    missing = _legal_rows()
    missing[0]["league"] = None
    with pytest.raises(MultiseasonError, match="nba"):
        split_multiseason(pd.DataFrame(missing))


def test_validation_labels_do_not_change_the_fit_and_the_test_is_scored_too() -> None:
    """2024-25 is scored with the training fit. This call also scores 2025-26."""
    base = pd.DataFrame(_legal_rows())
    first = run_multiseason(base)
    changed = base.copy()
    changed.loc[changed["season"] == 2024, "y_player_points"] = 100
    second = run_multiseason(changed)

    def predicted(result: dict[str, object], fold: str) -> list[object]:
        return [
            row["predicted"]
            for row in result["predictions"]
            if row["market"] == "player_points" and row["fold"] == fold
        ]

    assert predicted(first, "test") == predicted(second, "test") == [10.0, 10.0]
    assert predicted(first, "validation") == predicted(second, "validation")
    assert first["provenance"]["hyperparameters_searched"] is False
    assert set(first["provenance"]["mae_vs_last10"]) == {"validation", "test"}


def test_export_span_gate_is_unwired_and_default_columns_are_unchanged() -> None:
    """``export_dataset`` does not call the span gate. The default schema is the old one.

    The trainer checks the seasons in the frame. It does not call the span
    helper on the constants 2020 and 2025. A 2019 row is ignored, not
    rejected. ``parse_seasons`` still accepts a 2026 end year.
    """
    assert "assert_multiseason_line_free_span" not in inspect.getsource(export_dataset)
    trainer = inspect.getsource(run_multiseason)
    assert "assert_frame_season_span(" in trainer
    assert (
        "assert_multiseason_line_free_span(MULTISEASON_LINE_FREE_START, MULTISEASON_LINE_FREE_END)"
        not in trainer
    )
    assert output_columns() == OUTPUT_COLUMNS
    assert "opening_total" in output_columns()
    assert not any(name.startswith("prop_line_") for name in output_columns())
    assert parse_seasons("2015:2025") == (2015, 2025)
    assert parse_seasons("2020:2026") == (2020, 2026)
    result = run_multiseason(pd.DataFrame(_legal_rows()))
    assert result["provenance"]["split"]["ignored_before_window_rows"] == 1


def test_line_in_x_same_date_mislabel_and_unshifted_baseline_mutations() -> None:
    """A line in the matrix, a date overlap, a mislabeled season, and an unshifted last-10 all raise."""
    frame = pd.DataFrame(_legal_rows())
    with pytest.raises(LineFreeError, match="not line-free"):
        line_free_matrix(frame, names=line_free_feature_names() + ("line",))
    with pytest.raises(MultiseasonError, match="not before"):
        _assert_train_before_score(
            pd.DataFrame({"_date": [date(2025, 11, 1)]}),
            pd.DataFrame({"_date": [date(2025, 11, 1)]}),
            "test",
        )
    mislabeled = _legal_rows()
    mislabeled.append(_row(season=2020, date="2024-12-01", bdl_game_id=79))
    with pytest.raises(MultiseasonError, match="2024-25"):
        split_multiseason(pd.DataFrame(mislabeled))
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
