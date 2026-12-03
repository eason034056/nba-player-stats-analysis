"""Second QA pass for PR 150 at 5c97b95. Synthetic numbers only.

These tests do not open a database and do not call ``git show``.
"""

from __future__ import annotations

import inspect
from datetime import date

import numpy as np
import pandas as pd
import pytest

from app.ml.absence import ABSENCE_FEATURE_COLUMNS, OFFICIAL_COUNT_COLUMNS
from app.ml.edge_picks import EdgePickError, comparison_mae
from app.ml.edge_vs_line import (
    _last10_values,
    build_parser,
    injury_coverage,
    render_report,
    run_edge_study,
)
from app.ml.features import COUNT_COLUMNS, form_column_names
from app.ml.game_odds import ODDS_COUNT_COLUMNS
from app.ml.line_free import (
    LineFreeError,
    _DENY_PREFIXES,
    _DENY_TOKENS,
    _folded_name,
    assert_line_free_features,
    is_denied_feature,
    line_free_feature_names,
)
from app.ml.retrain_two_seasons import parse_real_opener_windows
from tests.spo164_rows import build_rows

# Names from the recheck. Each one is a line, a price, or a game total.
_PROBE = (
    "closing_price",
    "ClosingTotal",
    "closingSpread",
    "CLOSING_LINE",
    "over_price",
    "implied_total",
    "Opening_Total",
    "consensus_line",
    "alt_line",
)

# Denied only by the ``closing_`` prefix. No token and no "odds" substring.
_CLOSING_ONLY = ("closing_minutes", "ClosingMinutes", "closing_foo")


def _tokens(name: str) -> set[str]:
    return set(_folded_name(name).split("_"))


def test_probe_names_are_denied_and_the_allow_list_is_not() -> None:
    """The recheck names are denied. No current allow-list name is."""
    for name in _PROBE:
        assert is_denied_feature(name) is True
        with pytest.raises(LineFreeError):
            assert_line_free_features([name])
    dirty = [name for name in line_free_feature_names() if is_denied_feature(name)]
    assert dirty == []
    real_counts = (
        COUNT_COLUMNS + form_column_names() + OFFICIAL_COUNT_COLUMNS + ABSENCE_FEATURE_COLUMNS
    )
    leaked = [name for name in real_counts if _tokens(name) & _DENY_TOKENS]
    assert leaked == []
    # ``opening_total_books`` is a count of books, and the token ``total`` denies it.
    # It is an odds column, not an allow-list feature.
    assert "opening_total_books" in ODDS_COUNT_COLUMNS
    assert "total" in _tokens("opening_total_books")
    assert is_denied_feature("opening_total_books") is True
    assert "opening_total_books" not in line_free_feature_names()
    # A box-score name with the token ``total`` is denied today. None is on the list.
    assert is_denied_feature("reb_total") is True
    assert is_denied_feature("total_rebounds") is True


def test_closing_prefix_is_locked_without_a_deny_token() -> None:
    """``closing_minutes`` has no price, line, total, or odds piece.

    ``closing_price`` and ``ClosingTotal`` do not lock this prefix: each
    also matches a token. Removing ``closing_`` leaves those two denied
    and lets these three through.
    """
    assert "closing_" in _DENY_PREFIXES
    for name in _CLOSING_ONLY:
        assert is_denied_feature(name) is True
        assert _tokens(name).isdisjoint(_DENY_TOKENS)
        assert "odds" not in _folded_name(name)
        with pytest.raises(LineFreeError):
            assert_line_free_features([name])


def test_closing_price_and_ClosingTotal_survive_without_the_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dropping ``closing_`` does not free the two names the author named."""
    monkeypatch.setattr(
        "app.ml.line_free._DENY_PREFIXES",
        tuple(prefix for prefix in _DENY_PREFIXES if prefix != "closing_"),
    )
    assert is_denied_feature("closing_price") is True
    assert is_denied_feature("ClosingTotal") is True
    assert is_denied_feature("closingSpread") is True
    assert is_denied_feature("CLOSING_LINE") is True
    for name in _CLOSING_ONLY:
        assert is_denied_feature(name) is False


def test_comparison_mae_uses_one_mask_and_ignores_line_magnitude() -> None:
    """Prediction error is |actual - prediction| on the shared lined rows.

    Changing a finite line changes the line MAE only. A line of 0 stays.
    A missing last-10 drops that lined row from all three numbers.
    """
    actual = np.array([10.0, 10.0, 10.0, 10.0, 10.0])
    prediction = np.array([12.0, 14.0, 11.0, 10.0, 13.0])
    line = np.array([np.nan, 8.0, 9.0, 0.0, 7.0])
    last10 = np.array([1.0, 20.0, 30.0, 40.0, np.nan])
    scored = comparison_mae(actual, prediction, line, last10)
    assert scored["mae_rows"] == 3
    assert scored["mae_prediction"] == pytest.approx(5.0 / 3.0)
    assert scored["mae_line"] == pytest.approx(13.0 / 3.0)
    assert scored["mae_last10"] == pytest.approx(20.0)

    moved = np.array([np.nan, 1.0, 2.0, 3.0, 7.0])
    moved_score = comparison_mae(actual, prediction, moved, last10)
    assert moved_score["mae_rows"] == 3
    assert moved_score["mae_prediction"] == scored["mae_prediction"]
    assert moved_score["mae_line"] == pytest.approx(8.0)
    assert moved_score["mae_last10"] == scored["mae_last10"]

    # The unlined row is close. Counting it would pull the prediction MAE off 5/3.
    wide = float(np.mean(np.abs(actual[:4] - prediction[:4])))
    assert wide != pytest.approx(scored["mae_prediction"])


def test_all_missing_last10_does_not_erase_the_lined_comparison() -> None:
    actual = np.array([10.0, 10.0])
    prediction = np.array([12.0, 14.0])
    line = np.array([np.nan, 8.0])
    last10 = np.array([np.nan, np.nan])
    scored = comparison_mae(actual, prediction, line, last10)
    assert scored["mae_rows"] == 1
    assert scored["mae_prediction"] == pytest.approx(4.0)
    assert scored["mae_line"] == pytest.approx(2.0)
    assert scored["mae_last10"] is None


def test_last10_length_mismatch_raises() -> None:
    with pytest.raises(EdgePickError):
        comparison_mae(np.array([1.0]), np.array([1.0]), np.array([1.0]), np.array([1.0, 2.0]))


def test_last10_column_does_not_substitute_last5_when_last10_is_null() -> None:
    """``_last10_values`` reads the raw last-10 column. Last-5 is not used.

    A missing last-10 stays NaN. It is not filled with 0, and it is not
    replaced by a last-5 value.
    """
    raw = _last10_values(
        pd.DataFrame([{"pts_last_10": None, "pts_last_5": 9.0}]),
        "player_points",
    )
    assert np.isnan(raw[0])
    missing = _last10_values(
        pd.DataFrame([{"pts_last_10": None, "pts_last_5": None}]),
        "player_points",
    )
    assert np.isnan(missing[0])
    present = _last10_values(
        pd.DataFrame([{"pts_last_10": 11.0, "pts_last_5": 9.0}]),
        "player_points",
    )
    assert present[0] == pytest.approx(11.0)


def test_synthetic_must_be_passed_so_a_fixture_is_not_a_database_run() -> None:
    """The flag has no default. The study does not open a database.

    Omitting it is an error, so a fixture cannot be labeled as a database
    run by accident. Passing it marks that frame pending. Passing false
    marks the same frame as scored from the input.
    """
    assert inspect.signature(run_edge_study).parameters["synthetic"].default is inspect.Parameter.empty
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["--dataset", "fixture.json", "--out", "out.json", "--report", "report.md", "--eligibility-out", "elig.json"]
        )
    made_args = build_parser().parse_args(
        ["--dataset", "fixture.json", "--synthetic", "--out", "out.json", "--report", "report.md", "--eligibility-out", "elig.json"]
    )
    real_args = build_parser().parse_args(
        ["--dataset", "fixture.json", "--from-database", "--out", "out.json", "--report", "report.md", "--eligibility-out", "elig.json"]
    )
    assert made_args.synthetic is True
    assert real_args.synthetic is False
    frame = pd.DataFrame(build_rows())
    common = {
        "cutoff": date(2026, 1, 15),
        "windows": parse_real_opener_windows("2026-01-27:2026-03-22"),
        "draws": 1,
        "seed": 164,
        "recorded_at": "2026-12-03T00:00:00+00:00",
    }
    with pytest.raises(TypeError):
        run_edge_study(frame, **common)
    labeled = run_edge_study(frame, synthetic=True, **common)
    explicit = run_edge_study(frame, synthetic=False, **common)
    assert labeled["ran_against_database"] is False
    assert labeled["real_database_metrics"] == "PENDING"
    assert "not in this run" in render_report(labeled)
    assert explicit["synthetic"] is False
    assert explicit["ran_against_database"] is True
    assert explicit["real_database_metrics"] == "scored from the input dataset"
    assert "not marked synthetic" in render_report(explicit)
    assert "not in this run" not in render_report(explicit)


def test_injury_coverage_should_count_a_stored_zero_and_not_the_missing_flag() -> None:
    """Coverage means a stored number, including 0 players out.

    ``absence._missing_minutes`` returns 0.0 for an empty absence list.
    ``features_when_official_report_missing`` sets ``injury_report_missing``
    to 1 and leaves the minutes null. Available maps to ``p_out`` 0.0.
    Null stays missing. The non-zero rule does the opposite on the first
    two rows, and it drops the Available probability.
    """
    healthy = pd.DataFrame(
        {
            "team_missing_minutes": [0.0],
            "rot_out_n": [0],
            "injury_report_missing": [0],
            "player_injury_status": [None],
        }
    )
    missing_report = pd.DataFrame(
        {
            "team_missing_minutes": [None],
            "rot_out_n": [None],
            "injury_report_missing": [1],
            "player_injury_status": [None],
        }
    )
    blank = pd.DataFrame(
        {
            "team_missing_minutes": [None],
            "rot_out_n": [None],
            "injury_report_missing": [None],
            "player_injury_status": [None],
        }
    )
    available = pd.DataFrame(
        {
            "team_missing_minutes": [0.0],
            "player_injury_status": ["Available"],
        }
    )
    problems: list[str] = []
    if injury_coverage(blank)["rows_with_recorded_injury_value"] != 0:
        problems.append("an all-null row was counted")
    if injury_coverage(healthy)["rows_with_recorded_injury_value"] != 1:
        problems.append(
            "0 players out was counted as missing "
            f"(got {injury_coverage(healthy)['rows_with_recorded_injury_value']})"
        )
    if injury_coverage(missing_report)["rows_with_recorded_injury_value"] != 0:
        problems.append(
            "injury_report_missing=1 was counted as coverage "
            f"(got {injury_coverage(missing_report)['rows_with_recorded_injury_value']})"
        )
    if injury_coverage(available)["rows_with_player_p_out"] != 1:
        problems.append(
            "Available p_out 0 was left out of the p_out share "
            f"(got {injury_coverage(available)['rows_with_player_p_out']})"
        )
    assert problems == []
