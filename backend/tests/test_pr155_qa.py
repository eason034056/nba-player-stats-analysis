"""QA probes for PR #155 at 101c402. Synthetic rows only.

These lock gaps the review probes do not: a blank quote, an empty list,
a pandas null, the other knockout nights, and a season whose quote
column is present but empty. No external API body is typed here.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from app.ml.edge_vs_line import EdgeStudyError, _prices_for_market, _quotes_from_cell, choose_scaled_margin
from app.ml.line_free import LineFreeError, is_denied_feature, line_free_feature_names
from app.ml.multiseason import (
    NBA_CUP_CHAMPIONSHIP_DATES,
    _posted_prices,
    run_multiseason,
    split_multiseason,
)
from app.ml.prop_lines import (
    PropSnapshot,
    book_quotes_at_t,
    prices_at_posted_line,
    prop_book_quotes_column_names,
)
from tests.test_spo168_multiseason_line_free import _legal_rows, _row

UTC = timezone.utc
_STORED_OVER = -200
_STORED_UNDER = 180
_LINE = 10.0


def _implied(american: float) -> float:
    """American odds as an implied probability, vig included."""
    if american < 0:
        return abs(american) / (abs(american) + 100.0)
    return 100.0 / (american + 100.0)


def _american(probability: float) -> float:
    """Implied probability back to American odds. Above one half is a favorite."""
    if probability > 0.5:
        return -100.0 * probability / (1.0 - probability)
    return 100.0 * (1.0 - probability) / probability


def _median(values: list[float]) -> float:
    """Middle value, or the mean of the two middle values."""
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _study(cell: object, *, include_column: bool = True) -> tuple[float | None, float | None, int]:
    """Study-path price. The stored American price is -200/180 and must not leak."""
    row: dict[str, object] = {
        "date": "2025-11-01",
        "season": 2025,
        "y_player_points": 20.0,
        "prop_line_player_points": _LINE,
        "prop_over_odds_player_points": _STORED_OVER,
        "prop_under_odds_player_points": _STORED_UNDER,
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


def _multi(cell: object) -> tuple[float | None, float | None, bool]:
    """Multi-season price for one book_quotes cell. Stored prices are present and ignored."""
    return _posted_prices(
        {
            "evaluation_line": _LINE,
            "book_quotes": cell,
            "over_price": _STORED_OVER,
            "under_price": _STORED_UNDER,
        }
    )


def _skip(cell: object) -> None:
    """Both paths skip this cell and neither returns the stored -200/180."""
    study = _study(cell)
    multi = _multi(cell)
    assert study == (None, None, 1)
    assert multi == (None, None, False)
    assert study[0] != _STORED_OVER
    assert multi[0] != _STORED_OVER


def test_blank_empty_and_pandas_null_skip_on_both_paths_and_a_list_prices() -> None:
    """A blank, an empty list, and a pandas null are skips. A list matches the JSON text.

    The stored -200/180 must not come back. JSON null text is not a list,
    so both paths raise the study error.
    """
    for cell in ("", "   ", "\n", [], "[]", None, float("nan"), np.nan, pd.NA):
        _skip(cell)
    assert _quotes_from_cell("   ") is None
    assert _quotes_from_cell([]) == []
    books = [
        {"line": _LINE, "over": -110, "under": -110},
        {"line": _LINE, "over": 150, "under": -180},
        {"line": 12.5, "over": -300, "under": 250},
    ]
    expected_over = _american(_median([_implied(-110), _implied(150)]))
    expected_under = _american(_median([_implied(-110), _implied(-180)]))
    direct = prices_at_posted_line(books, _LINE)
    assert direct[2] is True
    assert direct[0] == pytest.approx(expected_over)
    assert direct[1] == pytest.approx(expected_under)
    assert direct[0] != pytest.approx(-110)
    text = json.dumps(books)
    for cell in (text, books):
        over, under, flag = _study(cell)
        multi_over, multi_under, posted = _multi(cell)
        assert flag == 0 and posted is True
        assert over == pytest.approx(expected_over)
        assert under == pytest.approx(expected_under)
        assert multi_over == pytest.approx(expected_over)
        assert multi_under == pytest.approx(expected_under)
        assert over != pytest.approx(_STORED_OVER)
    one_book = [{"line": _LINE, "over": -110, "under": -110}]
    kept = prices_at_posted_line(one_book, _LINE)
    assert kept[0] == pytest.approx(-110)
    assert kept[1] == pytest.approx(-110)
    assert _study(one_book)[0] == pytest.approx(-110)
    assert _multi(json.dumps(one_book))[0] == pytest.approx(-110)
    with pytest.raises(EdgeStudyError, match="not a list"):
        _quotes_from_cell("null")
    with pytest.raises(EdgeStudyError, match="not a list"):
        _multi("null")


def test_missing_quote_column_skips_and_does_not_keep_the_stored_price() -> None:
    """No quote column on the study path, and no book_quotes key, are skips."""
    assert _study(None, include_column=False) == (None, None, 1)
    assert _posted_prices(
        {"evaluation_line": _LINE, "over_price": _STORED_OVER, "under_price": _STORED_UNDER}
    ) == (None, None, False)


def test_export_quote_cell_is_json_never_null_or_blank() -> None:
    """book_quotes_at_t writes a JSON list. An empty book set is ``[]``, which both paths skip."""
    as_of = datetime(2026, 1, 1, tzinfo=UTC)
    empty = book_quotes_at_t(
        (),
        league="nba",
        bdl_game_id=1,
        bdl_player_id=1,
        market="player_points",
        as_of=as_of,
    )
    assert empty == "[]"
    _skip(empty)
    posted = book_quotes_at_t(
        (
            PropSnapshot(
                "nba",
                1,
                1,
                "draftkings",
                "player_points",
                "opening",
                as_of,
                _LINE,
                -110,
                -110,
            ),
        ),
        league="nba",
        bdl_game_id=1,
        bdl_player_id=1,
        market="player_points",
        as_of=as_of,
    )
    parsed = json.loads(posted)
    assert isinstance(parsed, list) and len(parsed) == 1
    assert parsed[0]["line"] == _LINE
    assert _study(posted)[0] == pytest.approx(-110)
    assert _multi(posted)[0] == pytest.approx(-110)


def test_other_knockout_nights_stay_and_cup_interactions_use_the_date() -> None:
    """Quarterfinal nights not in the constant still train. The date key runs after the window.

    A non-regular label on a championship date is not a cup drop. A
    stand-in on that date is a cup drop, not a pregame drop. A season
    before 2020 never reaches the cup count.
    """
    assert tuple(day.isoformat() for day in NBA_CUP_CHAMPIONSHIP_DATES) == (
        "2023-12-09",
        "2024-12-17",
        "2025-12-16",
    )
    staying = (
        (2023, "2023-12-05", "train", 7001),
        (2024, "2024-12-10", "validation", 7002),
        (2024, "2024-12-11", "validation", 7003),
        (2025, "2025-12-10", "test", 7004),
    )
    rows = _legal_rows()
    for season, day, _bucket, game_id in staying:
        rows.append(_row(season=season, date=day, bdl_game_id=game_id, bdl_player_id=90))
    rows.append(
        _row(
            season=2024,
            date="2024-12-17",
            bdl_game_id=7100,
            bdl_player_id=91,
            info_source="standin",
        )
    )
    rows.append(
        _row(
            season=2024,
            date="2024-12-17",
            bdl_game_id=7101,
            bdl_player_id=92,
            season_type="playoffs",
        )
    )
    rows.append(_row(season=2019, date="2023-12-09", bdl_game_id=7102, bdl_player_id=93))
    rows.append(_row(season=2024, date="2024-12-17", bdl_game_id=7103, bdl_player_id=94))
    rows.append(_row(season=2024, date="2024-12-17", bdl_game_id=7103, bdl_player_id=95))
    split = split_multiseason(pd.DataFrame(rows))
    folds = {
        "train": set(split.train["bdl_game_id"].tolist()),
        "validation": set(split.validation["bdl_game_id"].tolist()),
        "test": set(split.test["bdl_game_id"].tolist()),
    }
    for _season, _day, bucket, game_id in staying:
        assert game_id in folds[bucket]
    cup_ids = set(split.excluded_cup_championship["bdl_game_id"].tolist())
    assert 7100 in cup_ids
    assert 7100 not in set(split.excluded_not_pregame["bdl_game_id"].tolist())
    assert 7101 in set(split.excluded_not_regular["bdl_game_id"].tolist())
    assert 7101 not in cup_ids
    assert 7102 in set(split.ignored_before_window["bdl_game_id"].tolist())
    assert 7102 not in cup_ids
    assert cup_ids >= {7100, 7103}
    result = run_multiseason(pd.DataFrame(rows))
    provenance = result["provenance"]
    summary = provenance["split"]
    assert provenance["excluded_cup_championship_rows"] == summary["excluded_cup_championship_rows"] == 3
    assert provenance["excluded_cup_championship_by_date"] == summary["excluded_cup_championship_by_date"]
    assert provenance["excluded_cup_championship_by_date"]["2024-12-17"] == 3
    assert provenance["excluded_cup_championship_by_date"]["2023-12-09"] == 0
    assert provenance["excluded_cup_championship_by_date"]["2025-12-16"] == 0
    names = provenance["features_actually_fit"]
    assert "prop_line_player_points" not in names
    assert "prop_book_quotes_player_points" not in names
    assert "book_quotes" not in names
    assert "evaluation_line" not in names
    assert all(row["line_is_feature"] is False for row in result["predictions"])


def test_a_blank_quote_column_warns_and_the_season_stays_in_the_folds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A quote column that is blank on every row warns, and the fold sizes do not move.

    ``[]`` is a payload, so it does not warn. Removing the warning call
    fails this test. The skip total stays on the markets.
    """
    base = pd.DataFrame(_legal_rows())
    with caplog.at_level("WARNING"):
        silent = run_multiseason(base)
    caplog.clear()
    blank = base.copy()
    for name in prop_book_quotes_column_names():
        blank[name] = ""
    with caplog.at_level("WARNING"):
        warned = run_multiseason(blank)
    messages = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert any("no prop book quote columns" in message for message in messages)
    assert silent["provenance"]["split"]["train"]["rows"] == warned["provenance"]["split"]["train"]["rows"]
    assert silent["provenance"]["split"]["validation"]["rows"] == warned["provenance"]["split"]["validation"]["rows"]
    assert silent["provenance"]["split"]["test"]["rows"] == warned["provenance"]["split"]["test"]["rows"]
    assert warned["provenance"]["split"]["train"]["rows"] > 0

    def _skips(result: dict[str, object]) -> tuple[int, int]:
        skips = 0
        picks = 0
        groups = result["provenance"]["pick_scores"]["groups"]  # type: ignore[index]
        for group in groups.values():
            for block in (group.get("markets") or {}).values():
                skips += int(block["unposted_line_skips"])
                picks += int(block["model"]["n_picks"])
        return skips, picks

    assert _skips(warned) == _skips(silent) == (40, 0)
    caplog.clear()
    quoted = base.copy()
    payload = json.dumps([{"line": 22.5, "over": -110, "under": -110}])
    for name in prop_book_quotes_column_names():
        quoted[name] = payload
    with caplog.at_level("WARNING"):
        run_multiseason(quoted)
    quote_warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING" and "no prop book quote columns" in record.getMessage()
    ]
    assert quote_warnings == []


def test_line_and_quote_names_cannot_enter_either_feature_list() -> None:
    """The deny rule rejects the bet line and both quote names. The allow-list does not contain them."""
    allowed = line_free_feature_names()
    blocked = (
        "prop_line_player_points",
        "prop_book_quotes_player_points",
        "book_quotes",
        "evaluation_line",
        "line",
        "prop_over_odds_player_points",
    )
    for name in blocked:
        assert is_denied_feature(name) is True
        assert name not in allowed
        with pytest.raises(LineFreeError):
            from app.ml.line_free import assert_line_free_features

            assert_line_free_features([*allowed, name])
    from app.ml.multiseason import line_free_matrix

    frame = pd.DataFrame(_legal_rows())
    frame["prop_book_quotes_player_points"] = json.dumps([{"line": 22.5, "over": -110, "under": -110}])
    frame["book_quotes"] = frame["prop_book_quotes_player_points"]
    frame["evaluation_line"] = frame["y_player_points"]
    _matrix, names = line_free_matrix(frame)
    assert "prop_book_quotes_player_points" not in names
    assert "book_quotes" not in names
    assert "evaluation_line" not in names
    assert "prop_line_player_points" not in names
    empty = choose_scaled_margin(None, pd.DataFrame(), pd.DataFrame(), "player_points")
    assert empty["grid"] == [0.0]
    assert empty["used_fallback"] is True
