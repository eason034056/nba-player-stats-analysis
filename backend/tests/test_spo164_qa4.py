"""QA locks for 95516d0: held-out margin, posted-line prices, quote columns.

The prediction inside the poison test is fixed at 10 so a test-row outcome
can change the margin only by entering the held-out slice. Production files
are not edited by this module.
"""

from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import app.ml.edge_vs_line as edge_mod
from app.ml.build_dataset import OUTPUT_COLUMNS, output_columns
from app.ml.edge_picks import choose_margin
from app.ml.edge_vs_line import (
    EdgeFit,
    build_parser,
    choose_scaled_margin,
    parse_real_opener_windows,
    prediction_table,
    run_edge_study,
    split_training_dates,
)
from app.ml.labels import CATALOG_MARKETS
from app.ml.line_free import is_denied_feature
from app.ml.prop_lines import (
    _american_from_implied,
    _implied_probability,
    median_prop_prices_at_t,
    prices_at_posted_line,
    prop_book_quotes_column_names,
)
from tests.spo164_rows import build_rows

_REPO_DOCS = Path(__file__).resolve().parents[2] / "docs" / "decisions" / "SPO-164"
_RESULTS = _REPO_DOCS / "results.md"
_PROTOCOL = _REPO_DOCS / "protocol.md"


def _edge_commands(text: str) -> list[str]:
    commands: list[str] = []
    for block in __import__("re").findall(r"```(?:bash|sh)?\n(.*?)```", text, flags=__import__("re").S):
        if "app.ml.edge_vs_line" not in block:
            continue
        commands.append(block.replace("\\\n", " "))
    return commands


def test_real_run_command_parses_and_names_from_database() -> None:
    """The Real database section supplies the flag the CLI requires."""
    text = _RESULTS.read_text()
    assert "That run passes `--from-database`." in text
    assert "Omit `--synthetic`" not in text
    found = False
    for command in _edge_commands(text):
        if "--dataset <local-spo164.parquet>" not in command:
            continue
        found = True
        tokens = [token for token in command.split() if token != "\\"]
        start = tokens.index("-m")
        argv = [token for token in tokens[start:] if token not in {"-m", "app.ml.edge_vs_line"}]
        args = build_parser().parse_args(argv)
        assert args.synthetic is False
    assert found


def test_injury_count_key_is_recorded_not_nonzero() -> None:
    """The old nonzero name is gone. The recorded count is the same not-null count."""
    from app.ml.edge_vs_line import injury_coverage

    covered = injury_coverage(pd.DataFrame([{"team_missing_minutes": 0.0, "player_injury_status": None}]))
    assert covered["rows_with_recorded_injury_value"] == covered["rows_with_any_injury_value"] == 1
    assert "rows_with_nonzero_injury_value" not in covered


def _fake_fit(train: pd.DataFrame, seed: int) -> EdgeFit:
    return EdgeFit(
        models={market: object() for market in edge_mod.SUM_MARKETS},
        feature_names=(),
        features_actually_fit=(),
        features_dropped_all_missing_in_train=(),
        seed=seed,
    )


def _fake_predict(fit: EdgeFit, frame: pd.DataFrame, market: str) -> np.ndarray:
    return np.full(len(frame), 10.0)


def _fold_margins(frame: pd.DataFrame) -> list[tuple[str, float, tuple[str, ...]]]:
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
    found: list[tuple[str, float, tuple[str, ...]]] = []
    for fold in folds:
        detail = fold["margin_detail_by_market"]["player_points"]
        assert fold["margin_by_market"]["player_points"] == pytest.approx(detail["margin"])
        assert detail["grid"]
        nearest_grid_value = min(detail["grid"], key=lambda point: abs(float(point) - float(detail["margin"])))
        assert detail["margin"] == pytest.approx(nearest_grid_value)
        low = min(detail["grid"])
        high = max(detail["grid"])
        on_edge = math.isclose(detail["margin"], low, abs_tol=1e-9) or math.isclose(
            detail["margin"], high, abs_tol=1e-9
        )
        if detail["scaled"] and not detail["used_fallback"]:
            assert detail["hit_grid_edge"] is on_edge
        for market, market_detail in fold["margin_detail_by_market"].items():
            assert market_detail["grid"]
            assert fold["margin_by_market"][market] == pytest.approx(market_detail["margin"])
            assert set(market_detail["selection_dates"]).isdisjoint(
                _dates_between(fold["test_start"], fold["test_end"])
            )
        found.append(
            (
                fold["test_start"],
                float(detail["margin"]),
                tuple(detail["selection_dates"]),
            )
        )
    assert found
    return found


def _dates_between(start: str, end: str) -> set[str]:
    first = date.fromisoformat(start)
    last = date.fromisoformat(end)
    days: set[str] = set()
    cursor = first
    while cursor <= last:
        days.add(cursor.isoformat())
        cursor += timedelta(days=1)
    return days


def test_poisoned_test_fold_outcomes_do_not_change_the_margin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Extreme test-week results stay out of the margin. A leaky split would move it."""
    monkeypatch.setattr(edge_mod, "fit_edge_models", _fake_fit)
    monkeypatch.setattr(edge_mod, "predict_market", _fake_predict)
    clean = pd.DataFrame(build_rows())
    before = _fold_margins(clean)
    selected = {day for _start, _margin, days in before for day in days}
    poison = clean.copy()
    test_dates = poison["date"].isin(["2026-03-22"])
    assert int(test_dates.sum()) > 0
    assert "2026-03-22" not in selected
    losers = poison.index[test_dates][:5]
    winners = poison.index[test_dates][5:]
    poison.loc[losers, "prop_line_player_points"] = 9.0
    poison.loc[losers, "y_player_points"] = 0.0
    poison.loc[winners, "prop_line_player_points"] = 0.0
    poison.loc[winners, "y_player_points"] = 100.0
    assert _fold_margins(poison) == before


def test_empty_held_out_and_a_market_with_no_lines_fall_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """One date, an empty slice, or a market with no posted line keeps margin 0."""
    fit_dates, held_dates = split_training_dates([date(2026, 1, 27)])
    assert held_dates == ()
    called = {"choose": 0}

    def _spy(frame: pd.DataFrame, **kwargs: object) -> dict[str, object]:
        called["choose"] += 1
        return choose_margin(frame, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(edge_mod, "choose_margin", _spy)
    monkeypatch.setattr(edge_mod, "predict_market", _fake_predict)
    early = pd.DataFrame({"date": ["2026-01-27"], "y_player_points": [10.0]})
    empty = early.iloc[0:0]
    fit = _fake_fit(early, 164)
    alone = choose_scaled_margin(fit, early, empty, "player_points")
    assert alone["margin"] == 0.0
    assert alone["used_fallback"] is True
    assert alone["selection_dates"] == []
    assert called["choose"] == 0
    no_line = pd.DataFrame(
        {
            "date": ["2026-02-01", "2026-02-02"],
            "y_player_points": [1.0, 3.0],
            "prop_line_player_points": [np.nan, np.nan],
            "prop_over_odds_player_points": [np.nan, np.nan],
            "prop_under_odds_player_points": [np.nan, np.nan],
        }
    )
    missing = choose_scaled_margin(fit, early, no_line, "player_points")
    assert missing["used_fallback"] is True
    assert missing["margin"] == 0.0
    assert missing["grid"]
    assert called["choose"] == 1


def test_implied_probability_median_keeps_vig_and_each_side() -> None:
    """Negative, positive, and even-money prices. The median is of probabilities."""
    assert _implied_probability(-110) == pytest.approx(110 / 210)
    assert _implied_probability(150) == pytest.approx(100 / 250)
    assert _implied_probability(100) == pytest.approx(0.5)
    assert _implied_probability(-100) == pytest.approx(0.5)
    assert _implied_probability(50) is None
    assert _american_from_implied(110 / 210) == pytest.approx(-110)
    assert _american_from_implied(0.4) == pytest.approx(150)
    assert _american_from_implied(0.5) == pytest.approx(100)
    # -100 and +100 are the same probability. The reverse step writes +100.
    assert _american_from_implied(_implied_probability(-100)) == pytest.approx(100)

    negative = ({"line": 10, "over": -110, "under": -130}, {"line": 10, "over": -150, "under": -170})
    over, under, posted = prices_at_posted_line(negative, 10)
    assert posted is True
    over_p = ((110 / 210) + (150 / 250)) / 2
    under_p = ((130 / 230) + (170 / 270)) / 2
    assert over == pytest.approx(_american_from_implied(over_p))
    assert under == pytest.approx(_american_from_implied(under_p))
    assert over != pytest.approx(under)

    mixed = ({"line": 10, "over": -110, "under": 130}, {"line": 10, "over": 200, "under": -150})
    mixed_over, mixed_under, mixed_posted = prices_at_posted_line(mixed, 10)
    assert mixed_posted is True
    raw_american_over = (-110 + 200) / 2
    prob_over = ((110 / 210) + (100 / 300)) / 2
    assert mixed_over == pytest.approx(_american_from_implied(prob_over))
    assert mixed_over != pytest.approx(raw_american_over)
    # Both sides are -110. A no-vig price would be +100. The vig stays in.
    both = ({"line": 8, "over": -110, "under": -110},)
    vig_over, vig_under, vig_posted = prices_at_posted_line(both, 8)
    assert vig_posted is True
    assert vig_over == pytest.approx(-110)
    assert vig_under == pytest.approx(-110)

    skipped_over, skipped_under, skipped = prices_at_posted_line(both, 9)
    assert skipped is False
    assert skipped_over is None and skipped_under is None


def test_unposted_line_is_skipped_and_sides_do_not_share_a_price() -> None:
    """A line nobody posted is counted. Over and under keep their own quotes."""
    quotes = json.dumps(
        [
            {"book": "a", "line": 10.0, "over": -150, "under": 130},
            {"book": "b", "line": 12.0, "over": -110, "under": -110},
        ]
    )
    frame = pd.DataFrame(
        {
            "date": ["2026-02-01", "2026-02-01"],
            "prop_line_player_points": [11.0, 10.0],
            "prop_over_odds_player_points": [-200.0, -200.0],
            "prop_under_odds_player_points": [-200.0, -200.0],
            "prop_book_quotes_player_points": [quotes, quotes],
            "y_player_points": [20.0, 20.0],
        }
    )
    table = prediction_table(frame, "player_points", np.array([20.0, 20.0]))
    assert int(table["unposted_line_skip"].sum()) == 1
    assert math.isnan(float(table["line"].iloc[0]))
    assert float(table["over_price"].iloc[1]) == pytest.approx(-150)
    assert float(table["under_price"].iloc[1]) == pytest.approx(130)
    assert float(table["over_price"].iloc[1]) != float(table["under_price"].iloc[1])


def test_quote_columns_are_denied_and_absent_from_the_default_export() -> None:
    """Flag off keeps the old columns. Every quote name is a denied feature."""
    assert output_columns() == OUTPUT_COLUMNS
    assert output_columns(include_prop_lines=False, include_prop_prices=False) == OUTPUT_COLUMNS
    priced = output_columns(include_prop_lines=True, include_prop_prices=True)
    names = prop_book_quotes_column_names()
    assert names
    assert list(priced[-len(names) :]) == list(names)
    for name in names:
        assert name not in OUTPUT_COLUMNS
        assert is_denied_feature(name) is True
        assert is_denied_feature(name.upper()) is True
    assert is_denied_feature("prop_book_quotes_player_points") is True


def test_median_prop_prices_still_averages_raw_american_odds() -> None:
    """The non-study median is still the raw American median, including mixed lines."""
    from datetime import UTC, datetime, timedelta

    from app.ml.prop_lines import PropSnapshot

    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    rows = [
        PropSnapshot("nba", 1, 1, "draftkings", "player_points", "opening", stamp, 10, -110, -110),
        PropSnapshot("nba", 1, 1, "fanduel", "player_points", "opening", stamp, 12, -130, 105),
        PropSnapshot(
            "nba", 1, 1, "betmgm", "player_points", "opening", stamp + timedelta(seconds=1), 99, -300, -300
        ),
    ]
    over, under = median_prop_prices_at_t(
        rows,
        league="nba",
        bdl_game_id=1,
        bdl_player_id=1,
        market="player_points",
        as_of=stamp,
    )
    assert over == pytest.approx((-110 + -130) / 2)
    assert under == pytest.approx((-110 + 105) / 2)


def test_pricing_section_says_the_vig_stays_in_the_price() -> None:
    """The price section has to say this is the book's price, not a no-vig price."""
    text = _PROTOCOL.read_text()
    start = text.index("## Prices in the export")
    section = text[start:]
    assert "vig" in section.lower()
