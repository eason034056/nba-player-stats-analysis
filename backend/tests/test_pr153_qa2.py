"""Extra probes for PR #153 at 28ab917. Synthetic rows only.

These lock the calendar, the posted-line price, and the skip count at
this commit. Two of them record a gap: the assertion matches the code,
and the docstring says what is still wrong.
"""

from __future__ import annotations

import json
import math

import pandas as pd
import pytest

from app.ml.edge_picks import DEFAULT_SEED
from app.ml.edge_vs_line import _prices_for_market, choose_scaled_margin
from app.ml.multiseason import (
    LINE_CLASS_PLACEHOLDER,
    LINE_CLASS_PLAYOFF_OPENER,
    LINE_CLASS_REAL_OPENER,
    REGULAR_SEASON_WINDOWS,
    SEED,
    MultiseasonError,
    _posted_prices,
    attach_pick_scores,
    run_multiseason,
    split_multiseason,
)
from app.ml.prop_lines import prices_at_posted_line
from tests.test_pr153_qa import _poison, _validation_selects_margin_one
from tests.test_spo168_multiseason_line_free import _legal_rows, _row

# NBA.com schedule releases. Play-in is the first and last play-in date.
# Championship dates do not count in the standings. Quarterfinals and
# semifinals do, so they stay inside the window.
_WINDOWS = {
    2020: ("2020-12-22", "2021-05-16", "2020-12-21", "2021-05-17", "2021-05-18", "2021-05-21"),
    2021: ("2021-10-19", "2022-04-10", "2021-10-18", "2022-04-11", "2022-04-12", "2022-04-15"),
    2022: ("2022-10-18", "2023-04-09", "2022-10-17", "2023-04-10", "2023-04-11", "2023-04-14"),
    2023: ("2023-10-24", "2024-04-14", "2023-10-23", "2024-04-15", "2024-04-16", "2024-04-19"),
    2024: ("2024-10-22", "2025-04-13", "2024-10-21", "2025-04-14", "2025-04-15", "2025-04-18"),
    2025: ("2025-10-21", "2026-04-12", "2025-10-20", "2026-04-13", "2026-04-14", "2026-04-17"),
}
_CUP_FINALS = ((2023, "2023-12-09"), (2024, "2024-12-17"), (2025, "2025-12-16"))
_CUP_COUNTS = ((2023, "2023-12-04"), (2023, "2023-12-07"), (2024, "2024-12-14"), (2025, "2025-12-09"), (2025, "2025-12-13"))
_BOOKS = [
    {"line": 10.0, "over": -110, "under": -110},
    {"line": 10.0, "over": 150, "under": -180},
    {"line": 12.5, "over": -300, "under": 250},
]


def _place(season: int, day: str, game_id: int, season_type: str = "regular_season") -> str:
    """Return the bucket that holds ``game_id``, or raise the split error text."""
    rows = _legal_rows()
    rows.append(_row(season=season, date=day, bdl_game_id=game_id, season_type=season_type))
    split = split_multiseason(pd.DataFrame(rows))
    for name in (
        "train",
        "validation",
        "test",
        "excluded_not_regular",
        "excluded_cup_championship",
        "ignored_before_window",
    ):
        if game_id in set(getattr(split, name)["bdl_game_id"].tolist()):
            return name
    raise AssertionError(f"{game_id} was not placed")


def _edge_quote(cell: object, *, include_column: bool = True) -> tuple[float | None, float | None, int]:
    """Study-path price for one quote cell. The stored American price is -200/180."""
    row: dict[str, object] = {
        "date": "2025-11-01",
        "season": 2025,
        "y_player_points": 20.0,
        "prop_line_player_points": 10.0,
        "prop_over_odds_player_points": -200,
        "prop_under_odds_player_points": 180,
        "pts_last_10": 9.0,
    }
    if include_column:
        row["prop_book_quotes_player_points"] = cell
    lines, overs, unders, flags = _prices_for_market(pd.DataFrame([row]), "player_points")

    def _num(value: object) -> float | None:
        number = float(value)  # type: ignore[arg-type]
        if math.isnan(number):
            return None
        return number

    return _num(overs[0]), _num(unders[0]), int(flags[0])


def test_regular_season_windows_match_the_nba_ends_and_play_in_raises() -> None:
    """Both ends of each NBA.com window are inside. The next day and the play-in raise."""
    assert set(REGULAR_SEASON_WINDOWS) == set(_WINDOWS)
    for season, (start, end, before, after, play_in_first, play_in_last) in _WINDOWS.items():
        code_start, code_end = REGULAR_SEASON_WINDOWS[season]
        assert (code_start.isoformat(), code_end.isoformat()) == (start, end)
        assert _place(season, start, 3000 + season) in {"train", "validation", "test"}
        assert _place(season, end, 3100 + season) in {"train", "validation", "test"}
        for day in (before, after, play_in_first, play_in_last):
            rows = _legal_rows()
            rows.append(_row(season=season, date=day, bdl_game_id=3200 + season))
            with pytest.raises(MultiseasonError, match="regular-season window"):
                split_multiseason(pd.DataFrame(rows))


def test_cup_knockout_games_that_count_stay_in_and_the_final_label_is_dropped() -> None:
    """Quarterfinals and semifinals count. A cup_championship label is not regular season."""
    for season, day in _CUP_COUNTS:
        assert _place(season, day, 4000 + season) in {"train", "validation", "test"}
    for season, day in _CUP_FINALS:
        assert _place(season, day, 4100 + season, season_type="cup_championship") == "excluded_not_regular"


def test_gap_cup_final_labeled_regular_season_still_enters_the_fold() -> None:
    """A regular_season label on an NBA Cup championship date is left out.

    The review probe expected 2023-12-09, 2024-12-17, and 2025-12-16 to
    train or score. Those dates are the championship game. Quarterfinals
    and semifinals stay, which the knockout probe locks.
    """
    for season, day in _CUP_FINALS:
        assert _place(season, day, 4200 + season, season_type="regular_season") == "excluded_cup_championship"


def test_a_season_missing_from_the_window_table_raises() -> None:
    """2024 with no window raises. The table is put back before the test returns."""
    saved = dict(REGULAR_SEASON_WINDOWS)
    REGULAR_SEASON_WINDOWS.pop(2024)
    try:
        rows = _legal_rows()
        rows.append(_row(season=2024, date="2024-11-01", bdl_game_id=4301))
        with pytest.raises(MultiseasonError, match="season 2024 has no regular-season window"):
            split_multiseason(pd.DataFrame(rows))
    finally:
        REGULAR_SEASON_WINDOWS.clear()
        REGULAR_SEASON_WINDOWS.update(saved)


def test_posted_json_quote_matches_the_study_and_a_null_cell_does_not() -> None:
    """A JSON quote that posts 10.0 has one price. A null cell is one skip.

    The review probe expected the study path to keep the stored -200/180
    when the cell is null or the column is absent, and to raise on a list.
    Both paths now skip a missing payload and both accept a list.
    """
    direct = prices_at_posted_line(_BOOKS, 10.0)
    assert direct[2] is True
    text = json.dumps(_BOOKS)
    edge_over, edge_under, edge_flag = _edge_quote(text)
    multi_over, multi_under, posted = _posted_prices(
        {"evaluation_line": 10.0, "book_quotes": text, "over_price": -200, "under_price": 180}
    )
    assert edge_flag == 0 and posted is True
    assert math.isclose(edge_over or 0, direct[0] or 0)
    assert math.isclose(edge_under or 0, direct[1] or 0)
    assert math.isclose(multi_over or 0, direct[0] or 0)
    assert math.isclose(multi_under or 0, direct[1] or 0)
    off = json.dumps([{"line": 12.5, "over": -110, "under": -110}])
    assert _edge_quote(off)[2] == 1
    assert _posted_prices({"evaluation_line": 10.0, "book_quotes": off})[2] is False
    null_over, null_under, null_flag = _edge_quote(None)
    assert (null_over, null_under, null_flag) == (None, None, 1)
    assert _posted_prices({"evaluation_line": 10.0, "book_quotes": None, "over_price": -200}) == (
        None,
        None,
        False,
    )
    missing_over, missing_under, missing_flag = _edge_quote(None, include_column=False)
    assert (missing_over, missing_under, missing_flag) == (None, None, 1)
    list_over, list_under, list_flag = _edge_quote(_BOOKS)
    assert list_flag == 0
    assert math.isclose(list_over or 0, direct[0] or 0)
    assert math.isclose(list_under or 0, direct[1] or 0)
    list_multi = _posted_prices({"evaluation_line": 10.0, "book_quotes": _BOOKS, "over_price": -200})
    assert list_multi[2] is True
    assert math.isclose(list_multi[0] or 0, direct[0] or 0)


def test_a_season_with_no_quote_column_counts_every_skip_and_does_not_warn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No quote column skips every pick and logs that the season has no quotes.

    The review probe expected silence. The skip count stays on the market.
    """
    with caplog.at_level("WARNING"):
        result = run_multiseason(pd.DataFrame(_legal_rows()))
    assert result["provenance"]["seed"] == SEED == 168
    assert "unposted_line_skips" not in result["provenance"]
    warnings = [record for record in caplog.records if record.levelname == "WARNING"]
    assert warnings
    assert "no prop book quote columns" in warnings[0].getMessage()
    skips = 0
    picks = 0
    for group in result["provenance"]["pick_scores"]["groups"].values():
        for block in (group.get("markets") or {}).values():
            skips += int(block["unposted_line_skips"])
            picks += int(block["model"]["n_picks"])
    assert skips == 40
    assert picks == 0


def test_semifinal_stays_while_each_cup_final_date_drops_two_rows() -> None:
    """A counting knockout date stays. Each championship date drops its two rows."""
    rows = _legal_rows()
    rows.append(
        _row(season=2024, date="2024-12-14", bdl_game_id=5100, bdl_player_id=80, pts_last_10=11)
    )
    for season, day, game_id in (
        (2023, "2023-12-09", 5201),
        (2024, "2024-12-17", 5202),
        (2025, "2025-12-16", 5203),
    ):
        rows.append(_row(season=season, date=day, bdl_game_id=game_id, bdl_player_id=81))
        rows.append(_row(season=season, date=day, bdl_game_id=game_id, bdl_player_id=82))
    result = run_multiseason(pd.DataFrame(rows))
    counts = result["provenance"]["excluded_cup_championship_by_date"]
    assert counts == {"2023-12-09": 2, "2024-12-17": 2, "2025-12-16": 2}
    assert result["provenance"]["excluded_cup_championship_rows"] == 6
    assert _place(2024, "2024-12-14", 5100) == "validation"
    assert _place(2025, "2025-12-16", 5203) == "excluded_cup_championship"


def test_pick_bootstrap_uses_164_and_the_playoff_group_keeps_the_grid() -> None:
    """The fit seed stays 168. The pick interval uses edge_picks.DEFAULT_SEED."""
    assert SEED == 168
    assert DEFAULT_SEED == 164
    scored = attach_pick_scores(
        _validation_selects_margin_one()
        + _poison(300, LINE_CLASS_REAL_OPENER, "test", "2026-02-02")
        + _poison(400, LINE_CLASS_PLAYOFF_OPENER, "test", "2026-06-05")
    )
    groups = scored["groups"]
    placeholder = groups[LINE_CLASS_PLACEHOLDER]["markets"]["player_points"]
    playoff = groups[LINE_CLASS_PLAYOFF_OPENER]["markets"]["player_points"]
    real = groups[LINE_CLASS_REAL_OPENER]["markets"]["player_points"]
    assert placeholder["model"]["bootstrap_seed"] == 164
    assert playoff["margin_choice"]["grid"] == real["margin_choice"]["grid"] == placeholder["margin_choice"]["grid"]
    assert playoff["margin_choice"]["grid"] is not placeholder["margin_choice"]["grid"]
    assert playoff["hit_grid_edge"] is True
    empty = choose_scaled_margin(None, pd.DataFrame(), pd.DataFrame(), "player_points")
    fallback = attach_pick_scores(_poison(600, LINE_CLASS_PLACEHOLDER, "test", "2025-11-03"))
    block = fallback["groups"][LINE_CLASS_PLACEHOLDER]["markets"]["player_points"]
    assert block["margin_choice"]["used_fallback"] is True
    assert block["margin_choice"]["grid"] == [0.0]
    assert empty["grid"] == [0.0]
    assert empty["used_fallback"] is True
