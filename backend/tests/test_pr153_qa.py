"""Extra probes for PR #153. Synthetic rows only.

Four probes in the review described the code before this fix. Their
assertions now match the intended behavior:

- A regular_season date outside the NBA.com window raises.
- A season-2019 row is ignored before that window check.
- An empty validation set marks ``used_fallback``.
- Groups that receive the shared margin keep its grid and ``hit_grid_edge``.
- A line no book posted is skipped and counted. Stored prices are not used.
"""

from __future__ import annotations

import math
from datetime import date

import pandas as pd
import pytest

from app.ml.edge_picks import MARGIN_GRID, assign_picks, evaluate_edge_picks, summarize_picks
from app.ml.edge_vs_line import _prices_for_market, choose_scaled_margin
from app.ml.line_free import LineFreeError
from app.ml.line_free import assert_line_free_features as shared_assert
from app.ml.line_free import is_denied_feature as shared_denied
from app.ml.line_free import line_free_feature_names as shared_names
from app.ml.multiseason import (
    LINE_CLASS_PLACEHOLDER,
    LINE_CLASS_PLAYOFF_OPENER,
    LINE_CLASS_REAL_OPENER,
    MultiseasonError,
    assert_line_free_features,
    attach_pick_scores,
    blocked_feature_names,
    is_denied_feature,
    line_free_feature_names,
    line_free_matrix,
    split_multiseason,
)
from app.ml.prop_lines import prices_at_posted_line
from tests.test_spo168_multiseason_line_free import _legal_rows, _row

# Names #150's line_free denied or allowed. The boolean is the live answer.
_NAMES = {
    "ClosingLine": True,
    "CLOSINGLINE": True,
    "Closingline": True,
    "ClosingMinutes": True,
    "openingSpread": True,
    "n_books": True,
    "books": True,
    "book": True,
    "over_price": True,
    "consensus": True,
    "consensus_line": True,
    "alt_line": True,
    "prop_book_quotes_player_points": True,
    "vigorous": False,
    "lineup": False,
    "player_points": False,
    "pts_last_10": False,
    "closing_minutes": True,
    "Opening_Total": True,
}


def _bet(**kwargs: object) -> dict[str, object]:
    row: dict[str, object] = {
        "market": "player_points",
        "bdl_player_id": 7,
        "over_price": -110,
        "under_price": -110,
    }
    row.update(kwargs)
    return row


def _posted_bet(**kwargs: object) -> dict[str, object]:
    """A bet whose quotes post the evaluation line at -110/-110."""
    row = _bet(**kwargs)
    line = float(row["evaluation_line"])  # type: ignore[arg-type]
    row["book_quotes"] = [{"line": line, "over": -110, "under": -110}]
    return row


def _validation_selects_margin_one() -> list[dict[str, object]]:
    """Edges sit inside the 0 / 0.5 / 1 grid. Margin 1.0 is the unique winner."""
    return [
        _posted_bet(
            fold="validation",
            line_class=LINE_CLASS_PLACEHOLDER,
            date="2024-11-01",
            bdl_game_id=101,
            predicted=10.2,
            evaluation_line=10.0,
            actual=0.0,
        ),
        _posted_bet(
            fold="validation",
            line_class=LINE_CLASS_PLACEHOLDER,
            date="2024-12-01",
            bdl_game_id=102,
            predicted=10.7,
            evaluation_line=10.0,
            actual=0.0,
        ),
        _posted_bet(
            fold="validation",
            line_class=LINE_CLASS_PLACEHOLDER,
            date="2025-01-15",
            bdl_game_id=103,
            predicted=12.0,
            evaluation_line=10.0,
            actual=20.0,
        ),
    ]


def _poison(start_id: int, line_class: str, fold: str, day: str) -> list[dict[str, object]]:
    """Rows that select margin 0 when they are allowed to choose."""
    rows: list[dict[str, object]] = []
    for offset in range(5):
        rows.append(
            _posted_bet(
                fold=fold,
                line_class=line_class,
                date=day,
                bdl_game_id=start_id + offset,
                predicted=10.2,
                evaluation_line=10.0,
                actual=20.0,
            )
        )
    for offset in range(3):
        rows.append(
            _posted_bet(
                fold=fold,
                line_class=line_class,
                date=day,
                bdl_game_id=start_id + 10 + offset,
                predicted=12.0,
                evaluation_line=10.0,
                actual=0.0,
            )
        )
    return rows


def _margin(records: list[dict[str, object]]) -> float:
    scored = attach_pick_scores(records)
    block = scored["groups"][LINE_CLASS_PLACEHOLDER]["markets"]["player_points"]
    return float(block["margin"])


def test_names_match_line_free_and_the_allow_list_enters_the_matrix() -> None:
    """Identity is necessary. The matrix has to accept or reject the name too."""
    assert is_denied_feature is shared_denied
    assert assert_line_free_features is shared_assert
    allowed = line_free_feature_names()
    assert allowed == shared_names()
    assert len(allowed) == 40
    assert blocked_feature_names(allowed) == ()
    assert_line_free_features(allowed)
    values, columns = line_free_matrix(pd.DataFrame(_legal_rows()))
    assert columns == allowed
    assert values.shape[1] == 40
    frame = pd.DataFrame(_legal_rows())
    for name, denied in _NAMES.items():
        assert is_denied_feature(name) is shared_denied(name) is denied
        if denied or name not in allowed:
            with pytest.raises(LineFreeError, match="not line-free"):
                line_free_matrix(frame, names=("is_home", name))
        else:
            _, cols = line_free_matrix(frame, names=(name,))
            assert cols == (name,)


def test_poisoned_test_outcomes_leave_the_chosen_margin_alone() -> None:
    """Validation rows choose the margin. Test, real-opener, and playoff rows do not."""
    base = _validation_selects_margin_one()
    assert _margin(base) == 1.0
    poisoned = (
        base
        + _poison(200, LINE_CLASS_PLACEHOLDER, "test", "2025-11-02")
        + _poison(300, LINE_CLASS_REAL_OPENER, "test", "2026-02-02")
        + _poison(400, LINE_CLASS_PLAYOFF_OPENER, "test", "2026-06-05")
    )
    scored = attach_pick_scores(poisoned)
    groups = scored["groups"]
    for name in (LINE_CLASS_PLACEHOLDER, LINE_CLASS_REAL_OPENER, LINE_CLASS_PLAYOFF_OPENER):
        block = groups[name]["markets"]["player_points"]
        assert float(block["margin"]) == 1.0
    placeholder = groups[LINE_CLASS_PLACEHOLDER]["markets"]["player_points"]
    assert placeholder["margin_choice"]["rows"] == "train"
    assert [item["margin"] for item in placeholder["margin_choice"]["grid"]] == list(MARGIN_GRID)
    assert placeholder["test_rows"] == 8
    assert max(date(2024, 11, 1), date(2024, 12, 1), date(2025, 1, 15)) < min(
        date(2025, 11, 2),
        date(2026, 2, 2),
        date(2026, 6, 5),
    )
    # The same rows, labeled validation, do move the margin. The poison is live.
    leaked = base + _poison(500, LINE_CLASS_PLACEHOLDER, "validation", "2025-03-01")
    assert _margin(leaked) == 0.0
    real = groups[LINE_CLASS_REAL_OPENER]["markets"]["player_points"]
    assert real["margin_choice"]["grid"] == placeholder["margin_choice"]["grid"]
    assert real["margin_choice"]["grid"] != []
    assert real["hit_grid_edge"] is True
    assert placeholder["hit_grid_edge"] is True
    assert placeholder["margin_hit_grid_edge"] is True


def test_empty_validation_keeps_margin_zero_and_marks_fallback() -> None:
    """No validation row leaves margin 0 and marks the fallback, as the edge study does."""
    only_test = _poison(600, LINE_CLASS_PLACEHOLDER, "test", "2025-11-03")
    block = attach_pick_scores(only_test)["groups"][LINE_CLASS_PLACEHOLDER]["markets"]["player_points"]
    assert float(block["margin"]) == 0.0
    assert block["margin_choice"]["used_fallback"] is True
    fallback = choose_scaled_margin(None, pd.DataFrame(), pd.DataFrame(), "player_points")
    assert fallback["margin"] == 0.0
    assert fallback["used_fallback"] is True


def test_game_71_raises_because_july_2021_is_the_finals() -> None:
    """A playoff on 2021-07-20 is dropped. The same date labeled regular season raises."""
    rows = _legal_rows()
    rows.append(_row(season=2020, date="2021-05-16", bdl_game_id=60))
    rows.append(_row(season=2020, date="2021-07-20", bdl_game_id=70, season_type="playoffs"))
    split = split_multiseason(pd.DataFrame(rows))
    assert 60 in set(split.train["bdl_game_id"].tolist())
    assert 70 in set(split.excluded_not_regular["bdl_game_id"].tolist())
    regular = _legal_rows()
    regular.append(_row(season=2020, date="2021-07-20", bdl_game_id=71, season_type="regular_season"))
    with pytest.raises(MultiseasonError, match="2021-07-20") as caught:
        split_multiseason(pd.DataFrame(regular))
    assert "regular-season window" in str(caught.value)
    assert "Finals" in str(caught.value)


def test_gap_june_2021_regular_season_still_trains() -> None:
    """Dates outside the NBA.com regular-season window raise.

    The review probe expected these regular_season labels to enter a fold.
    That probe no longer applies. 2021-05-16, the last 2020-21 regular-season
    date, is covered by ``test_game_71_raises_because_july_2021_is_the_finals``.
    """
    cases = (
        (2020, "2021-05-17", 208, "train"),
        (2020, "2021-06-15", 61, "train"),
        (2020, "2020-10-22", 206, "train"),
        (2021, "2022-06-16", 201, "train"),
        (2022, "2023-06-12", 202, "train"),
        (2023, "2024-06-17", 203, "train"),
        (2024, "2025-06-22", 204, "validation"),
        (2025, "2026-06-20", 205, "test"),
    )
    for season, day, game_id, _fold in cases:
        rows = _legal_rows()
        rows.append(_row(season=season, date=day, bdl_game_id=game_id))
        with pytest.raises(MultiseasonError, match="regular-season window"):
            split_multiseason(pd.DataFrame(rows))


def test_gap_pre_2020_july_regular_season_aborts_the_split() -> None:
    """A season-2019 row is ignored before the window check, including July 2021.

    The review probe expected the regular_season label to abort the split.
    That probe no longer applies.
    """
    playoff = _legal_rows()
    playoff.append(_row(season=2019, date="2021-07-20", bdl_game_id=91, season_type="playoffs"))
    split = split_multiseason(pd.DataFrame(playoff))
    assert 91 in set(split.ignored_before_window["bdl_game_id"].tolist())
    regular = _legal_rows()
    regular.append(_row(season=2019, date="2021-07-20", bdl_game_id=90, season_type="regular_season"))
    ignored = split_multiseason(pd.DataFrame(regular))
    assert 90 in set(ignored.ignored_before_window["bdl_game_id"].tolist())


def test_posted_line_prices_keep_vig_and_each_side() -> None:
    """Median of implied probabilities, converted back. A -110/-110 pair stays -110."""
    over, under, posted = prices_at_posted_line(
        [
            {"line": 10.0, "over": -110, "under": -110},
            {"line": 10.0, "over": 150, "under": -180},
            {"line": 12.5, "over": -300, "under": 250},
        ],
        10.0,
    )
    assert posted is True
    assert over is not None and under is not None
    assert math.isclose(over, 116.49484536082474, rel_tol=0, abs_tol=1e-9)
    assert math.isclose(under, -140.0, rel_tol=0, abs_tol=1e-9)
    pair_over, pair_under, pair_posted = prices_at_posted_line(
        [{"line": 10.0, "over": -110, "under": -110}],
        10.0,
    )
    assert pair_posted is True
    assert math.isclose(pair_over or 0, -110)
    assert math.isclose(pair_under or 0, -110)
    missing_over, missing_under, missing_posted = prices_at_posted_line(
        [{"line": 12.5, "over": -110, "under": -110}],
        10.0,
    )
    assert (missing_over, missing_under, missing_posted) == (None, None, False)
    one_over, one_under, one_posted = prices_at_posted_line(
        [{"line": 10.0, "over": -110, "under": None}],
        10.0,
    )
    assert one_posted is True and one_under is None and math.isclose(one_over or 0, -110)


def test_evaluate_edge_picks_prices_each_side_and_skips_a_blank_line() -> None:
    """An over win at -150 pays 100/150. The under price is not used for that bet."""
    frame = pd.DataFrame(
        [
            {
                "game_date": "2025-11-01",
                "prediction": 12.0,
                "line": 10.0,
                "actual": 20.0,
                "over_price": -150,
                "under_price": 200,
            },
            {
                "game_date": "2025-11-02",
                "prediction": 8.0,
                "line": 10.0,
                "actual": 0.0,
                "over_price": 200,
                "under_price": -150,
            },
        ]
    )
    picks = assign_picks(frame, 0.0)
    assert list(picks["side"]) == [1, -1]
    settled = summarize_picks(picks, draws=1, seed=1)
    assert settled["n_picks"] == 2
    assert settled["n_priced"] == 2
    assert math.isclose(float(settled["roi"]), 100.0 / 150.0)
    frame.loc[0, "over_price"] = None
    skipped = summarize_picks(assign_picks(frame, 0.0), draws=1, seed=1)
    assert skipped["n_picks"] == 2
    assert skipped["n_priced"] == 1
    blank = frame.copy()
    blank["line"] = None
    blank_score = evaluate_edge_picks(blank, margin=0.0, draws=1, seed=1)
    assert blank_score["model"]["n_picks"] == 0


def test_gap_attach_pick_scores_ignores_book_quotes_and_skip_counts() -> None:
    """A line no book posted is a skip. The stored American price is not used.

    The review probe expected a bet and no skip count. That probe no longer
    applies. ``_prices_for_market`` on the study path is unchanged.
    """
    quote_frame = pd.DataFrame(
        [
            {
                "date": "2025-11-01",
                "season": 2025,
                "y_player_points": 20.0,
                "prop_line_player_points": 10.0,
                "prop_over_odds_player_points": -110,
                "prop_under_odds_player_points": -110,
                "pts_last_10": 9.0,
                "prop_book_quotes_player_points": '[{"line": 12.5, "over": -110, "under": -110}]',
            }
        ]
    )
    lines, overs, unders, flags = _prices_for_market(quote_frame, "player_points")
    assert int(flags[0]) == 1
    assert math.isnan(lines[0]) and math.isnan(overs[0]) and math.isnan(unders[0])
    adapted = attach_pick_scores(
        [
            _bet(
                fold="test",
                line_class=LINE_CLASS_PLACEHOLDER,
                date="2025-11-01",
                bdl_game_id=9,
                predicted=12.0,
                evaluation_line=10.0,
                actual=20.0,
                book_quotes='[{"line": 12.5, "over": -110, "under": -110}]',
            )
        ]
    )
    block = adapted["groups"][LINE_CLASS_PLACEHOLDER]["markets"]["player_points"]
    assert block["model"]["n_picks"] == 0
    assert block["unposted_line_skips"] == 1
    missing = attach_pick_scores(
        [
            _bet(
                fold="test",
                line_class=LINE_CLASS_PLACEHOLDER,
                date="2025-11-01",
                bdl_game_id=9,
                predicted=12.0,
                evaluation_line=10.0,
                actual=20.0,
            )
        ]
    )
    missing_block = missing["groups"][LINE_CLASS_PLACEHOLDER]["markets"]["player_points"]
    assert missing_block["model"]["n_picks"] == 0
    assert missing_block["unposted_line_skips"] == 1
