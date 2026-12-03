"""QA locks for the ecea700 injury, deny, and synthetic fixes.

The behavior tests pass on that commit. Each one is aimed at one mutation:
dropping the missing-report column filter, counting only non-zero injury
values, ignoring a p_out of 0, removing the closing-prefix or books rule,
giving ``synthetic`` a default, or reading last-5 when last-10 is missing.
The documented-command test fails while ``results.md`` omits the required flag.
"""

from __future__ import annotations

import inspect
import json
import re
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.ml.edge_vs_line import (
    _last10_values,
    build_parser,
    injury_coverage,
    parse_real_opener_windows,
    run_edge_study,
)
from app.ml.line_free import is_denied_feature, line_free_feature_names

_REPO = Path(__file__).resolve().parents[2]
_PROTOCOL = _REPO / "docs" / "decisions" / "SPO-164" / "protocol.md"
_RESULTS = _REPO / "docs" / "decisions" / "SPO-164" / "results.md"
_METRICS = _REPO / "docs" / "decisions" / "SPO-164" / "synthetic_metrics.json"


def _coverage(**values: object) -> dict[str, object]:
    return injury_coverage(pd.DataFrame([values]))


def test_four_synthetic_injury_rows_count_a_stored_zero_and_not_the_flag() -> None:
    """A stored 0 is present. The missing-report flag alone is not. Available counts."""
    healthy = _coverage(
        team_missing_minutes=0.0,
        rot_out_n=0,
        injury_report_missing=0,
        player_injury_status=None,
    )
    missing_report = _coverage(
        team_missing_minutes=None,
        rot_out_n=None,
        injury_report_missing=1,
        player_injury_status=None,
    )
    blank = _coverage(
        team_missing_minutes=None,
        rot_out_n=None,
        injury_report_missing=None,
        player_injury_status=None,
    )
    available = _coverage(
        team_missing_minutes=0.0,
        rot_out_n=0,
        injury_report_missing=0,
        player_injury_status="Available",
    )
    assert healthy["rows_with_any_injury_value"] == 1
    assert healthy["rows_with_player_p_out"] == 0
    assert missing_report["rows_with_any_injury_value"] == 0
    assert missing_report["rows_with_player_p_out"] == 0
    assert blank["rows_with_any_injury_value"] == 0
    assert blank["rows_with_player_p_out"] == 0
    assert available["rows_with_any_injury_value"] == 1
    assert available["rows_with_player_p_out"] == 1
    assert healthy["zero_counts_as_coverage"] is True
    assert healthy["missing_report_flag_counts_as_coverage"] is False


def test_a_stored_zero_still_counts_when_the_missing_flag_is_also_set() -> None:
    """Dropping the flag must not hide a real zero on the same row."""
    row = _coverage(
        team_missing_minutes=0.0,
        injury_report_missing=1,
        player_injury_status=None,
    )
    assert row["rows_with_any_injury_value"] == 1
    assert row["rows_with_player_p_out"] == 0


def test_closing_prefix_and_books_token_deny_names_with_no_other_token() -> None:
    """closing_ and the books piece are each enough. The allow-list stays open."""
    denied = (
        "closing_minutes",
        "ClosingMinutes",
        "ClosingLine",
        "CLOSINGLINE",
        "Closingline",
        "n_books",
        "books",
    )
    assert [name for name in denied if not is_denied_feature(name)] == []
    assert is_denied_feature("vigorous") is False
    assert is_denied_feature("lineup") is False
    allowed = line_free_feature_names()
    assert len(allowed) == 40
    assert [name for name in allowed if is_denied_feature(name)] == []


def test_last10_is_the_raw_column_and_a_missing_window_stays_nan() -> None:
    """Last-5 does not fill a null last-10. A stored last-10 of 0 stays 0."""
    frame = pd.DataFrame(
        {
            "pts_last_10": [None, 11.0, 0.0],
            "pts_last_5": [9.0, 9.0, 9.0],
        }
    )
    got = _last10_values(frame, "player_points")
    assert np.isnan(got[0])
    assert got[1] == 11.0
    assert got[2] == 0.0
    combo = pd.DataFrame(
        {
            "pts_last_10": [10.0],
            "reb_last_10": [None],
            "pts_last_5": [1.0],
            "reb_last_5": [1.0],
        }
    )
    assert np.isnan(_last10_values(combo, "player_points_rebounds")[0])


def test_protocol_documents_raw_last10_and_the_shared_mask() -> None:
    """The scoring section says last-10 is raw, and when a lined row is dropped."""
    text = _PROTOCOL.read_text()
    assert "It does not fall back to last-5." in text
    assert "When any last-10 value is finite, a lined row whose last-10 is missing is left out of all three as well." in text
    assert "When every last-10 is missing, the prediction and the line still use the lined rows" in text


def test_results_code_version_matches_the_json() -> None:
    """The prose sha and the fixture sha are the same string."""
    payload = json.loads(_METRICS.read_text())
    match = re.search(r"`code_version` is `([0-9a-f]+)`", _RESULTS.read_text())
    assert match is not None
    assert match.group(1) == payload["code_version"]


def test_synthetic_has_no_default_and_the_cli_requires_one_flag() -> None:
    """Omitting the flag cannot label a fixture as a database run."""
    assert inspect.signature(run_edge_study).parameters["synthetic"].default is inspect.Parameter.empty
    with pytest.raises(TypeError, match="synthetic"):
        run_edge_study(
            pd.DataFrame(),
            cutoff=date(2026, 1, 15),
            windows=parse_real_opener_windows("2026-01-27:2026-03-22"),
        )
    base = ["--dataset", "rows.parquet", "--out", "out.json", "--report", "out.md", "--eligibility-out", "elig.json"]
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(base)
    with pytest.raises(SystemExit):
        parser.parse_args([*base, "--synthetic", "--from-database"])
    assert parser.parse_args([*base, "--synthetic"]).synthetic is True
    assert parser.parse_args([*base, "--from-database"]).synthetic is False


def _python_calls(text: str, name: str) -> list[str]:
    pattern = re.compile(rf"\b{name}\(")
    calls: list[str] = []
    start = 0
    while True:
        found = pattern.search(text, start)
        if found is None:
            break
        index = found.end()
        depth = 1
        while index < len(text) and depth:
            if text[index] == "(":
                depth += 1
            elif text[index] == ")":
                depth -= 1
            index += 1
        calls.append(text[found.start() : index])
        start = index
    return calls


def test_every_python_caller_passes_synthetic() -> None:
    """A new call that omits the keyword is a fixture labeled by accident."""
    roots = (_REPO / "backend" / "app", _REPO / "backend" / "tests", _REPO / "scripts")
    missing: list[str] = []
    for root in roots:
        if not root.exists():
            continue
        for path in root.rglob("*.py"):
            if path.name == Path(__file__).name:
                continue
            text = path.read_text()
            for call in _python_calls(text, "run_edge_study"):
                start = text.find(call)
                if text[max(0, start - 4) : start] == "def ":
                    continue
                if "synthetic=" in call:
                    continue
                prefix = text[max(0, start - 160) : start]
                if "pytest.raises(TypeError)" in prefix:
                    continue
                missing.append(f"{path.relative_to(_REPO)}: {call.splitlines()[0]}")
    assert missing == []


def _edge_commands(text: str) -> list[str]:
    commands: list[str] = []
    for block in re.findall(r"```(?:bash|sh)?\n(.*?)```", text, flags=re.S):
        if "app.ml.edge_vs_line" not in block:
            continue
        flat = block.replace("\\\n", " ")
        commands.append(flat)
    return commands


def test_every_documented_cli_command_passes_one_origin_flag() -> None:
    """The written commands must parse. Omitting both flags exits."""
    docs = [
        _RESULTS,
        _PROTOCOL,
        _REPO / "docs" / "decisions" / "SPO-164" / "synthetic_report.md",
        _REPO / "docs" / "task-summaries" / "SPO-164-residual-vs-line.md",
    ]
    parser = build_parser()
    seen = 0
    broken: list[str] = []
    for path in docs:
        for command in _edge_commands(path.read_text()):
            seen += 1
            tokens = [token for token in command.split() if token != "\\"]
            start = tokens.index("-m")
            argv = [token for token in tokens[start:] if token not in {"-m", "app.ml.edge_vs_line"}]
            try:
                parser.parse_args(argv)
            except SystemExit:
                broken.append(path.name + ": " + " ".join(argv))
    assert seen >= 1
    assert broken == []
