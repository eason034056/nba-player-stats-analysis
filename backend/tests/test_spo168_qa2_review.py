"""Second-pass probes for the line-free split.

Synthetic rows only. These tests try to break the calendar, the deny
list, the league check, the validation gate, and the empty database URL.

Three probes from the earlier review no longer describe the code, so
their assertions were updated:

- A 2021-07-20 ``regular_season`` row now raises. The playoff row on
  that date is still excluded.
- The deny list is ``line_free.is_denied_feature``. The probe that
  expected the two rules to disagree now expects the same answer.
- ``mae_vs_last10`` raises when the shifted pre-game flag is missing.
  The separate pick-group check is unchanged.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from app.ml.baseline import LINE_COLUMNS, NAIVE_COMPONENTS, POST_TIP_COLUMNS
from app.ml.build_dataset import (
    MULTISEASON_LINE_FREE_END,
    MULTISEASON_LINE_FREE_START,
)
from app.ml.game_odds import ODDS_COLUMNS
from app.ml.labels import CATALOG_MARKETS
from app.ml.line_free import is_denied_feature as shared_is_denied_feature
from app.ml.load import LoadError, dsn_from_env
from app.ml.multiseason import (
    DOCUMENTED_EXPORT_COMMAND,
    MultiseasonError,
    assert_frame_season_span,
    attach_pick_scores,
    is_denied_feature,
    mae_vs_last10,
    run_multiseason,
    score_test_fold,
    season_start_year,
    split_multiseason,
)
from app.ml.prop_lines import prop_line_column_names
from tests.test_spo168_multiseason_line_free import _legal_rows, _row

_REPO = Path(__file__).resolve().parents[2]
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_PR150_PREFIXES = (
    "closing_",
    "opening_",
    "line_",
    "prop_",
    "implied_",
    "y_",
    "vig_",
    "team_implied_",
    "opp_implied_",
)
_PR150_TOKENS = frozenset({"vig", "line", "spread", "total", "price", "book", "consensus"})
_PR150_EXACT = frozenset(
    {
        "game_odds_snapshots",
        "player_prop_snapshots",
        "missing_line",
        "line_missing",
        "implied_prob",
        "implied_probability",
        "no_vig_prob",
        "line_movement",
    }
)


def _fold_pr150(name: str) -> str:
    """Case-fold the way PR #150 at e20dae0 folds a feature name."""
    return _CAMEL.sub("_", name).lower()


def _denied_by_pr150(name: str) -> bool:
    """Return the PR #150 deny rule for one name.

    This is a local copy of ``is_denied_feature`` at e20dae0. It is not
    imported from that branch. CamelCase gains an underscore before the
    fold, and ``book`` or ``price`` is denied as a whole token.
    """
    folded = _fold_pr150(name)
    known = {_fold_pr150(item) for item in ODDS_COLUMNS + LINE_COLUMNS + prop_line_column_names() + POST_TIP_COLUMNS}
    for market in CATALOG_MARKETS:
        known.add(f"prop_over_odds_{market}")
        known.add(f"prop_under_odds_{market}")
    known.update(_PR150_EXACT)
    if folded in known or folded.startswith(_PR150_PREFIXES):
        return True
    if "odds" in folded or "moneyline" in folded or folded.endswith("_odds"):
        return True
    return any(token in _PR150_TOKENS for token in folded.split("_"))


def test_july_2021_is_accepted_and_the_bubble_skips_the_date_map() -> None:
    """2021-07-20 maps to 2020. A 2019 row never reaches that map.

    A playoff row on 2021-07-20 is excluded. A regular-season label on
    the same date raises, because July 2021 is outside the regular window.
    """
    assert season_start_year(date(2021, 7, 1)) == 2020
    assert season_start_year(date(2021, 7, 20)) == 2020
    assert season_start_year(date(2021, 7, 31)) == 2020
    with pytest.raises(MultiseasonError, match="outside an Oct-Jun"):
        season_start_year(date(2021, 8, 1))
    with pytest.raises(MultiseasonError, match="outside an Oct-Jun"):
        season_start_year(date(2022, 7, 1))
    with pytest.raises(MultiseasonError, match="outside an Oct-Jun"):
        season_start_year(date(2020, 8, 15))

    source = inspect.getsource(split_multiseason)
    assert source.index("season < MULTISEASON_LINE_FREE_START") < source.index("season_start_year(day)")
    assert source.index("season_start_year(day)") < source.index("HEADLINE_SEASON_TYPE")

    rows = _legal_rows()
    rows.append(_row(season=2020, date="2021-07-20", bdl_game_id=70, season_type="playoffs"))
    rows.append(_row(season=2019, date="2020-08-15", bdl_game_id=80, season_type="playoffs"))
    rows.append(_row(season=2019, date="2020-10-11", bdl_game_id=81))
    split = split_multiseason(pd.DataFrame(rows))
    excluded = {int(value) for value in split.excluded_not_regular["bdl_game_id"].tolist()}
    ignored = {int(value) for value in split.ignored_before_window["bdl_game_id"].tolist()}
    trained = {int(value) for value in split.train["bdl_game_id"].tolist()}
    assert 70 in excluded
    assert 70 not in trained
    assert {11, 80, 81} <= ignored
    assert ignored.isdisjoint(excluded)
    assert ignored.isdisjoint(trained)

    regular = _legal_rows()
    regular.append(_row(season=2020, date="2021-07-20", bdl_game_id=71, season_type="regular_season"))
    with pytest.raises(MultiseasonError, match="regular-season window"):
        split_multiseason(pd.DataFrame(regular))


def test_deny_list_matches_line_free() -> None:
    """Every listed name gets the same answer as the shared deny rule.

    The earlier probe expected these names to disagree. That probe no
    longer applies: multiseason calls ``line_free.is_denied_feature``.
    """
    assert is_denied_feature is shared_is_denied_feature
    same_answer = (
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
        "vigorous",
        "vigorish",
        "closing_price",
        "implied_prob",
        "moneyline_home",
        "Opening_Total",
        "Price",
        "lineup",
        "HomeScore",
    )
    for name in same_answer:
        assert is_denied_feature(name) is shared_is_denied_feature(name)
    assert is_denied_feature("vigorous") is False
    assert is_denied_feature("lineup") is False
    assert is_denied_feature("ClosingTotal") is True
    # The copied e20dae0 rule misses a bare ``closing`` prefix. The live
    # rule denies the name. The copy is not the expected answer.
    assert _denied_by_pr150("book_count") is True
    assert is_denied_feature("book_count") is True


def test_league_value_is_checked_not_only_documented() -> None:
    """Upper case, a trailing space, and a non-nba argument all raise."""
    for bad in ("NBA", "nba ", "Nba"):
        rows = _legal_rows()
        rows[0]["league"] = bad
        with pytest.raises(MultiseasonError, match="nba"):
            split_multiseason(pd.DataFrame(rows))
    with pytest.raises(MultiseasonError, match="nba"):
        split_multiseason(pd.DataFrame(_legal_rows()), league="NBA")


def test_gate_precedes_test_scoring_and_the_span_reads_the_frame() -> None:
    """A failing gate does not score the test. Season 2026 is read from the frame."""
    source = inspect.getsource(run_multiseason)
    assert source.index("assert_frame_season_span(frame)") < source.index("split_multiseason(frame)")
    assert source.index("split.test.empty") < source.index("validation_stop_gate")
    assert source.index("score_validation_fold") < source.index("validation_stop_gate")
    assert source.index("validation_stop_gate") < source.index("score_test_fold")
    assert MULTISEASON_LINE_FREE_START == 2020
    assert MULTISEASON_LINE_FREE_END == 2025

    legal = pd.DataFrame(_legal_rows())
    assert_frame_season_span(legal)
    poisoned = legal.copy()
    poisoned.loc[poisoned.index[0], "season"] = 2026
    with pytest.raises(MultiseasonError, match="2026-27"):
        assert_frame_season_span(poisoned)
    only_old = pd.DataFrame([_row(season=2019, date="2020-01-10", bdl_game_id=11)])
    with pytest.raises(MultiseasonError, match="no season from 2020-21"):
        assert_frame_season_span(only_old)

    rows = _legal_rows()
    for row in rows:
        if row["bdl_game_id"] not in (5, 6):
            continue
        for stat in ("pts", "reb", "ast", "fg3m", "stl", "blk"):
            row[f"{stat}_last_10"] = 8
            row[f"{stat}_last_5"] = 8
        for _market, stats in NAIVE_COMPONENTS.items():
            row[f"y_{_market}"] = 8 * len(stats)
    calls: list[str] = []

    def wrapped(split, fitted, names):  # type: ignore[no-untyped-def]
        calls.append("test")
        return score_test_fold(split, fitted, names)

    monkey = pytest.MonkeyPatch()
    monkey.setattr("app.ml.multiseason.score_test_fold", wrapped)
    try:
        built = split_multiseason(pd.DataFrame(rows))
        assert not built.test.empty
        result = run_multiseason(pd.DataFrame(rows))
    finally:
        monkey.undo()
    assert result["provenance"]["validation_stop_gate"]["failed"] is True
    assert result["provenance"]["test_scored"] is False
    assert calls == []
    assert [row for row in result["predictions"] if row["fold"] == "test"] == []


def test_unshifted_last10_raises_and_pick_groups_stay_apart() -> None:
    """A missing pre-game flag raises. Line classes are separate calls.

    The earlier probe expected MAE 0 for an unshifted last-10. That
    probe no longer applies.
    """
    with pytest.raises(MultiseasonError, match="shifted pre-game"):
        mae_vs_last10(
            [{"market": "player_points", "actual": 14, "predicted": 10, "naive_last10": 14}]
        )

    seen: list[set[int]] = []

    def evaluator(records: list[dict[str, object]]) -> dict[str, object]:
        seen.append({int(row["bdl_game_id"]) for row in records})
        return {"status": "called"}

    attach_pick_scores(
        [
            {"line_class": "real_opener", "date": "2025-11-01", "bdl_game_id": 1},
            {"line_class": "placeholder_first_seen_by_t", "date": "2026-02-01", "bdl_game_id": 2},
            {"date": "2026-02-15", "bdl_game_id": 3},
            {"date": "2026-06-05", "bdl_game_id": 4},
        ],
        evaluator,
    )
    assert seen == [{1, 3}, {2}, {4}]


def test_empty_database_url_does_not_connect_or_fall_back(tmp_path: Path) -> None:
    """An empty DATABASE_URL does not open a socket or become the default DSN."""
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(
        "import socket\n"
        "def _blocked(*_args, **_kwargs):\n"
        "    raise RuntimeError('connection attempted')\n"
        "socket.create_connection = _blocked\n"
        "socket.socket.connect = lambda self, addr: (_ for _ in ()).throw("
        "RuntimeError('connection attempted'))\n",
        encoding="utf-8",
    )
    dataset = tmp_path / "rows.json"
    dataset.write_text(json.dumps(_legal_rows()), encoding="utf-8")
    env = os.environ.copy()
    env["DATABASE_URL"] = ""
    env.pop("ML_DATABASE_URL", None)
    env.pop("PGHOST", None)
    env.pop("PGHOSTADDR", None)
    env["PYTHONPATH"] = str(hook) + os.pathsep + env.get("PYTHONPATH", "")
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.ml.retrain_multiseason",
            "--dataset",
            str(dataset),
            "--predictions",
            str(tmp_path / "predictions.json"),
            "--provenance",
            str(tmp_path / "provenance.json"),
        ],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    assert "connection attempted" not in completed.stderr
    assert "connection attempted" not in completed.stdout

    classify = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os\n"
            "os.environ['DATABASE_URL'] = ''\n"
            "os.environ.pop('ML_DATABASE_URL', None)\n"
            "from app.settings import Settings\n"
            "url = Settings().database_url\n"
            "print('empty' if url == '' else ('fallback_5432' if '5432' in url else 'other'))\n",
        ],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
        capture_output=True,
        text=True,
        env={key: value for key, value in env.items() if key != "PYTHONPATH"},
    )
    assert classify.returncode == 0, classify.stderr
    assert classify.stdout.strip() == "empty"


def test_export_reads_ml_database_url_and_docs_use_the_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The export DSN comes from ML_DATABASE_URL. An unset name does not borrow DATABASE_URL.

    The task summary now uses the localhost placeholder. The old probe
    expected ``DATABASE_URL=""`` and the sentence that every July raises.
    Those two checks no longer apply.
    """
    monkeypatch.setenv("DATABASE_URL", "postgresql://qa@127.0.0.1:5441/qa")
    monkeypatch.delenv("ML_DATABASE_URL", raising=False)
    with pytest.raises(LoadError, match="ML_DATABASE_URL"):
        dsn_from_env("ML_DATABASE_URL")
    placeholder = "postgresql://<user>@<host>:<port>/<db>"
    monkeypatch.setenv("ML_DATABASE_URL", placeholder)
    assert dsn_from_env("ML_DATABASE_URL") == placeholder
    assert f"ML_DATABASE_URL={placeholder}" in DOCUMENTED_EXPORT_COMMAND
    results = (_REPO / "docs/decisions/SPO-168/results.md").read_text(encoding="utf-8")
    assert f"ML_DATABASE_URL={placeholder}" in results
    summary = (_REPO / "docs/task-summaries/SPO-168-multiseason-line-free.md").read_text(encoding="utf-8")
    local = "ML_DATABASE_URL=postgresql://<user>@localhost:<port>/<db>"
    assert local in summary
    assert 'DATABASE_URL=""' not in summary
    leakage = (_REPO / "docs/decisions/SPO-168/leakage_risk.md").read_text(encoding="utf-8")
    assert "July, August, and September raise." not in leakage
    assert "regular_season" in leakage
