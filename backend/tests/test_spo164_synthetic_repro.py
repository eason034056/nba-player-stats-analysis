"""The checked-in synthetic fixture must reproduce the checked-in metrics.

The documented command reads ``tests/fixtures/spo164/dataset.json``. A row
with no quote column is now a skip, so that file has to carry one book at
the stored line. This test runs that command and compares the numbers.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pandas as pd
import pytest

from app.ml.edge_vs_line import _usable, main

_REPO = Path(__file__).resolve().parents[2]
_DATASET = _REPO / "backend" / "tests" / "fixtures" / "spo164" / "dataset.json"
_METRICS = _REPO / "docs" / "decisions" / "SPO-164" / "synthetic_metrics.json"
# The interpreter and the library name the machine that wrote the file.
# CI runs 3.11. The numbers below these stamps still have to match.
_STAMP_KEYS = {
    "code_version",
    "command",
    "recorded_at",
    "python_version",
    "library_version",
}


def _same(left: object, right: object, path: str) -> None:
    """Compare two JSON values. Stamps and wall-clock fields are ignored."""
    if isinstance(left, dict) and isinstance(right, dict):
        assert set(left) - _STAMP_KEYS == set(right) - _STAMP_KEYS, path
        for key in left:
            if key in _STAMP_KEYS:
                continue
            _same(left[key], right[key], f"{path}.{key}")
        return
    if isinstance(left, list) and isinstance(right, list):
        assert len(left) == len(right), path
        for index, (item, other) in enumerate(zip(left, right, strict=True)):
            _same(item, other, f"{path}[{index}]")
        return
    if isinstance(left, float) and isinstance(right, float):
        if math.isnan(left) and math.isnan(right):
            return
        assert math.isclose(left, right, rel_tol=0.0, abs_tol=0.0), f"{path}: {left} != {right}"
        return
    assert left == right, f"{path}: {left!r} != {right!r}"


def test_documented_command_reproduces_synthetic_metrics(tmp_path: Path) -> None:
    """The fixture command writes the same picks, ROI, and skips as the committed file."""
    out = tmp_path / "synthetic_metrics.json"
    report = tmp_path / "synthetic_report.md"
    eligibility = tmp_path / "synthetic_eligibility.json"
    code = main(
        [
            "--dataset",
            str(_DATASET),
            "--synthetic",
            "--bootstrap-draws",
            "2000",
            "--seed",
            "164",
            "--out",
            str(out),
            "--report",
            str(report),
            "--eligibility-out",
            str(eligibility),
            "--code-version",
            "95516d0",
        ]
    )
    assert code == 0
    fresh = json.loads(out.read_text(encoding="utf-8"))
    committed = json.loads(_METRICS.read_text(encoding="utf-8"))
    _same(fresh, committed, "synthetic_metrics")
    points = next(row for row in fresh["eligibility_candidates"] if row["market"] == "player_points")
    blocks = next(row for row in fresh["eligibility_candidates"] if row["market"] == "player_blocks")
    assert points["n_picks"] == 20
    assert points["unposted_line_skips"] == 0
    assert points["roi"] == pytest.approx(100 / 110)
    assert blocks["n_picks"] == 0
    assert blocks["unposted_line_skips"] == 20


def test_blank_quote_string_is_a_skip_on_the_study_path() -> None:
    """A blank quote cell is a skip. Keeping the stored price fails this test."""
    from app.ml.edge_vs_line import _prices_for_market

    frame = pd.DataFrame(
        [
            {
                "prop_line_player_points": 10.0,
                "prop_over_odds_player_points": -200,
                "prop_under_odds_player_points": 180,
                "prop_book_quotes_player_points": "   ",
            }
        ]
    )
    _lines, overs, unders, flags = _prices_for_market(frame, "player_points")
    assert int(flags[0]) == 1
    assert math.isnan(float(overs[0]))
    assert math.isnan(float(unders[0]))


def test_edge_study_drops_a_cup_final_labeled_regular_season() -> None:
    """2024-12-17 and 2025-12-16 stay out. A semifinal date stays in."""
    frame = pd.DataFrame(
        [
            {"date": "2024-12-17", "season": 2024, "info_source": "pregame", "season_type": "regular_season", "bdl_game_id": 1},
            {"date": "2024-12-14", "season": 2024, "info_source": "pregame", "season_type": "regular_season", "bdl_game_id": 2},
            {"date": "2025-12-16", "season": 2025, "info_source": "pregame", "season_type": "regular_season", "bdl_game_id": 3},
            {"date": "2025-12-09", "season": 2025, "info_source": "pregame", "season_type": "regular_season", "bdl_game_id": 4},
        ]
    )
    kept = set(_usable(frame)["bdl_game_id"].tolist())
    assert kept == {2, 4}
