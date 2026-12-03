"""QA probes for PR 158 (shifted last-5 fallback) at 547b725.

Synthetic rows only. No database and no live API. Each test is one review
point. Run from ``backend/``::

    DATABASE_URL="" python -m pytest tests/test_spo168_qa3_pr158.py -q

``mae_vs_last10`` is the scorer. It keeps a row only when the actual, the
prediction, and ``naive_last10`` are all present, then asks
``_accepted_baseline_window`` which window that number is. ``last10`` means
the caller set ``last10_pregame`` and did not label the row ``last5``.
``last5`` means the stored number matches ``naive_projection`` of the
shifted columns. Anything else raises ``MultiseasonError``.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from app.ml.baseline import naive_projection
from app.ml.edge_vs_line import _last10_values
from app.ml.features import features_for_target
from app.ml.load import GameRecord, StatRecord
from app.ml.multiseason import (
    MultiseasonError,
    _accepted_baseline_window,
    _naive_window,
    mae_vs_last10,
    run_multiseason,
    split_multiseason,
)
from tests.test_spo168_multiseason_line_free import _legal_rows

_REPO = Path(__file__).resolve().parents[2]


def _points(**overrides: object) -> dict[str, object]:
    """One synthetic points record. ``overrides`` replace the shifted last-5 row.

    The default is a pre-game last-5: no last-10 column, last-5 equal to 10,
    and ``naive_last10`` holding that same 10. ``mae_vs_last10`` should
    accept it and count it as the fallback.
    """
    row: dict[str, object] = {
        "market": "player_points",
        "actual": 12,
        "predicted": 10,
        "naive_last10": 10.0,
        "naive_window": "last5",
        "last10_pregame": False,
        "pts_last_10": None,
        "pts_last_5": 10.0,
    }
    row.update(overrides)
    return row


def _played(game_id: int, day: int, pts: int, league: str = "nba") -> StatRecord:
    """One synthetic played game. The id and the points are made up."""
    return StatRecord(
        league=league,
        bdl_game_id=game_id,
        bdl_player_id=7,
        bdl_team_id=1,
        season=2023,
        game_date=date(2024, 1, day),
        dnp=False,
        seconds_played=100,
        pts=pts,
        reb=1,
        ast=1,
        fg3m=1,
        stl=1,
        blk=1,
    )


def _schedule(game_id: int, day: int) -> GameRecord:
    """The schedule row for ``_played``. Home team 1 matches the stat row."""
    return GameRecord(
        league="nba",
        bdl_game_id=game_id,
        season=2023,
        game_date=date(2024, 1, day),
        datetime_utc=None,
        season_type="regular_season",
        home_team_id=1,
    )


def test_leaky_last5_and_a_non_window_raise() -> None:
    """A last-5 that includes the current game raises, and so does any other non-window.

    Seven earlier games score 10, so the shifted last-5 is 10. Putting the
    current game (30) into that window changes the mean to 14. That 14 is
    not the column. A row with neither column, and a row whose label is
    not ``last10`` or ``last5``, are not windows either.
    """
    with pytest.raises(MultiseasonError, match="shifted pre-game"):
        mae_vs_last10([_points(naive_last10=14.0, actual=30)])
    with pytest.raises(MultiseasonError, match="shifted pre-game"):
        mae_vs_last10(
            [
                _points(
                    naive_last10=9.0,
                    naive_window=None,
                    pts_last_10=None,
                    pts_last_5=None,
                )
            ]
        )
    with pytest.raises(MultiseasonError, match="shifted pre-game"):
        mae_vs_last10([_points(naive_window="season")])
    with pytest.raises(MultiseasonError, match="shifted pre-game"):
        mae_vs_last10(
            [
                {
                    "market": "player_points",
                    "actual": 30,
                    "predicted": 10,
                    "naive_last10": 30,
                }
            ]
        )


def test_label_value_mismatch_raises_in_both_directions() -> None:
    """A last-10 label on a last-5 value raises, and a last-5 label on a last-10 value raises.

    The first row is labeled ``last10`` but the only column is last-5 and
    the flag is false, so the label does not match the window. The next two
    are labeled ``last5`` while the number equals the last-10 column (12)
    and not the last-5 column (8), with the flag true and then false.
    """
    labeled_last10_but_value_is_last5 = _points(
        naive_last10=8.0,
        naive_window="last10",
        last10_pregame=False,
        pts_last_10=None,
        pts_last_5=8.0,
    )
    labeled_last5_but_value_is_last10 = _points(
        naive_last10=12.0,
        naive_window="last5",
        last10_pregame=True,
        pts_last_10=12.0,
        pts_last_5=8.0,
    )
    same_with_flag_false = dict(labeled_last5_but_value_is_last10, last10_pregame=False)
    for row in (
        labeled_last10_but_value_is_last5,
        labeled_last5_but_value_is_last10,
        same_with_flag_false,
    ):
        with pytest.raises(MultiseasonError, match="shifted pre-game"):
            mae_vs_last10([row])


def test_last10_flag_accepts_a_number_that_equals_last5() -> None:
    """``last10_pregame`` true skips the value check.

    The columns say last-10 is 12 and last-5 is 8. The stored number is 8,
    the last-5 mean, and the label says ``last10``. ``_accepted_baseline_window``
    returns ``last10`` on the flag alone, so the row is scored and the
    fallback count stays 0. The baseline error is ``|12 - 8|``, the last-5
    number, while the block still calls that row last-10.
    """
    row = _points(
        actual=12,
        predicted=10,
        naive_last10=8.0,
        naive_window="last10",
        last10_pregame=True,
        pts_last_10=12.0,
        pts_last_5=8.0,
    )
    assert _accepted_baseline_window(row, "player_points") == "last10"
    scored = mae_vs_last10([row])["player_points"]
    assert scored == {
        "mae": 2.0,
        "naive_last10_mae": 4.0,
        "row_count": 1,
        "last5_fallback_row_count": 0,
    }


def test_missing_label_keeps_the_last10_flag_ahead_of_last5_columns() -> None:
    """A missing label with ``last10_pregame`` true is last-10 before the columns are read.

    The columns are a last-5 fallback and the number matches that last-5.
    ``_accepted_baseline_window`` still returns ``last10`` because the flag
    is checked first. Swapping the two branches would count this row as
    ``last5``.
    """
    row = _points(
        naive_last10=8.0,
        naive_window=None,
        last10_pregame=True,
        pts_last_10=None,
        pts_last_5=8.0,
    )
    assert _accepted_baseline_window(row, "player_points") == "last10"
    scored = mae_vs_last10([row])["player_points"]
    assert scored["last5_fallback_row_count"] == 0
    assert scored["naive_last10_mae"] == 4.0


def test_tolerance_accepts_float_dust_and_rejects_a_real_gap() -> None:
    """``1e-9`` absolute tolerance keeps float dust and rejects a different window.

    ``naive_projection`` reads the stored column. A JSON round trip of an
    awkward mean still matches. Half a billionth is inside the tolerance.
    Two billionths, one tenth, and 0.2 (one count inside a 5-game window)
    are not. A last-10 and a last-5 that differ by that dust stay labeled
    ``last10``, because the label follows which columns exist.
    """
    dust = _points(naive_last10=10.0 + 5e-10)
    scored = mae_vs_last10([dust])["player_points"]
    assert scored["last5_fallback_row_count"] == 1
    assert scored["row_count"] == 1
    for gap in (2e-9, 0.1, 0.2):
        with pytest.raises(MultiseasonError, match="shifted pre-game"):
            mae_vs_last10([_points(naive_last10=10.0 + gap)])

    awkward = 22.0 / 3.0
    round_tripped = json.loads(json.dumps(_points(naive_last10=awkward, pts_last_5=awkward)))
    assert mae_vs_last10([round_tripped])["player_points"]["last5_fallback_row_count"] == 1

    near = {"pts_last_10": 10.0, "pts_last_5": 10.0 + 5e-10}
    assert _naive_window(near, "player_points") == "last10"
    labeled = _points(
        naive_last10=10.0 + 5e-10,
        naive_window="last10",
        last10_pregame=True,
        pts_last_10=10.0,
        pts_last_5=10.0 + 5e-10,
    )
    assert mae_vs_last10([labeled])["player_points"]["last5_fallback_row_count"] == 0


def test_mixed_combo_is_labeled_last5_and_sums_each_component_window() -> None:
    """A PRA row that mixes windows is labeled ``last5``, and the number is the component sum.

    Points have a last-10 of 20 and a last-5 of 10. Rebounds and assists
    have only a last-5. ``naive_projection`` adds 20 + 6 + 4. It does not
    add the three last-5 means (10 + 6 + 4). The pure last-5 sum is rejected.
    ``_naive_window`` returns ``last5`` when any component used last-5, so
    the fallback count is 1 for that one row.
    """
    market = "player_points_rebounds_assists"
    columns = {
        "pts_last_10": 20.0,
        "pts_last_5": 10.0,
        "reb_last_10": None,
        "reb_last_5": 6.0,
        "ast_last_10": None,
        "ast_last_5": 4.0,
    }
    component_sum = naive_projection(columns, market)
    pure_last5 = 10.0 + 6.0 + 4.0
    assert component_sum == 30.0
    assert pure_last5 == 20.0
    assert _naive_window(columns, market) == "last5"
    assert "at least one component" in (_naive_window.__doc__ or "")
    assert "sum the component" in (naive_projection.__doc__ or "")

    accepted = {
        "market": market,
        "actual": 40,
        "predicted": 30,
        "naive_last10": component_sum,
        "naive_window": "last5",
        "last10_pregame": False,
        **columns,
    }
    block = mae_vs_last10([accepted])[market]
    assert block == {
        "mae": 10.0,
        "naive_last10_mae": 10.0,
        "row_count": 1,
        "last5_fallback_row_count": 1,
    }
    rejected = dict(accepted, naive_last10=pure_last5)
    with pytest.raises(MultiseasonError, match="shifted pre-game"):
        mae_vs_last10([rejected])


def test_mixed_combo_on_the_trainer_path_counts_one_fallback_row() -> None:
    """The trainer writes the same mixed label the helper does.

    One validation row keeps a points last-10 and drops the rebound and
    assist last-10. That row's PRA number is the component sum, its window
    is ``last5``, and ``last10_pregame`` stays false. Points on that same
    row stay ``last10``. The other validation row is untouched, so the PRA
    fallback count is 1 out of 2 paired rows.
    """
    rows = _legal_rows()
    for row in rows:
        if row["bdl_game_id"] != 5:
            continue
        row["reb_last_10"] = None
        row["reb_last_5"] = 6
        row["ast_last_10"] = None
        row["ast_last_5"] = 4
    result = run_multiseason(pd.DataFrame(rows))
    pra = [
        row
        for row in result["predictions"]
        if row["market"] == "player_points_rebounds_assists" and row["bdl_game_id"] == 5
    ]
    assert len(pra) == 1
    assert pra[0]["naive_window"] == "last5"
    assert pra[0]["last10_pregame"] is False
    assert pra[0]["naive_last10"] == 11.0 + 6.0 + 4.0
    points = [
        row
        for row in result["predictions"]
        if row["market"] == "player_points" and row["bdl_game_id"] == 5
    ]
    assert points[0]["naive_window"] == "last10"
    assert points[0]["last10_pregame"] is True
    validation = result["provenance"]["mae_vs_last10"]["validation"]
    assert validation["player_points_rebounds_assists"]["last5_fallback_row_count"] == 1
    assert validation["player_points_rebounds_assists"]["row_count"] == 2
    assert validation["player_points"]["last5_fallback_row_count"] == 0


def test_empty_windows_stay_out_of_both_means_and_the_fallback_count() -> None:
    """A row with no window changes neither mean and is not a fallback row.

    The empty row's model error is 100. The two paired errors are 1 and 3,
    so the model MAE is 2. Including the empty row would make it
    ``(1 + 3 + 100) / 3``. The baseline MAE uses those same two rows.
    A last-5 row with no prediction is paired with nothing, so it does not
    add to ``row_count`` or ``last5_fallback_row_count``. A market with no
    paired row stores zeros and null means, not a silent different n.
    """
    rows = [
        _points(
            market="player_points",
            actual=100,
            predicted=0,
            naive_last10=None,
            naive_window=None,
            pts_last_10=None,
            pts_last_5=None,
        ),
        _points(
            actual=12,
            predicted=11,
            naive_last10=10.0,
            naive_window="last10",
            last10_pregame=True,
            pts_last_10=10.0,
            pts_last_5=9.0,
        ),
        _points(actual=8, predicted=11, naive_last10=9.0, pts_last_5=9.0),
        _points(actual=50, predicted=None, naive_last10=9.0, pts_last_5=9.0),
        {
            "market": "player_rebounds",
            "actual": 4,
            "predicted": 1,
            "naive_last10": None,
            "naive_window": None,
            "last10_pregame": False,
            "reb_last_10": None,
            "reb_last_5": None,
        },
    ]
    scored = mae_vs_last10(rows)
    assert scored["player_points"] == {
        "mae": 2.0,
        "naive_last10_mae": 1.5,
        "row_count": 2,
        "last5_fallback_row_count": 1,
    }
    assert scored["player_rebounds"] == {
        "mae": None,
        "naive_last10_mae": None,
        "row_count": 0,
        "last5_fallback_row_count": 0,
    }
    assert "player_double_double" not in scored


def test_form_windows_drop_the_current_game_the_same_day_and_other_leagues() -> None:
    """``features_for_target`` is the shift. The scorer trusts those columns.

    Five NBA games of 8, then a same-league game on the target date that
    scores 99, stay at a last-5 of 8. A game from another league on the
    most recent prior date scores 99 and stays out, so the last-5 is still
    8. Four prior games leave both windows empty. Ten prior games fill last-10.
    """
    prior = [_played(index, index, 8) for index in range(1, 6)]
    target = _played(9, 9, 40)
    same_day = _played(8, 9, 99)
    built = features_for_target(prior + [same_day, target], target, _schedule(9, 9))
    assert built["pts_last_5"] == 8.0
    assert built["pts_last_10"] is None

    other_league = [_played(6, 6, 99, league="wnba")]
    kept = features_for_target(prior + other_league + [target], target, _schedule(9, 9))
    assert kept["pts_last_5"] == 8.0

    four = features_for_target(prior[:4] + [target], target, _schedule(9, 9))
    assert four["pts_last_5"] is None
    assert four["pts_last_10"] is None

    ten = [_played(index, index, 4) for index in range(1, 11)]
    later = _played(20, 20, 40)
    full = features_for_target(ten + [later], later, _schedule(20, 20))
    assert full["pts_last_10"] == 4.0
    assert full["pts_last_5"] == 4.0
    assert _naive_window(
        {"pts_last_10": full["pts_last_10"], "pts_last_5": full["pts_last_5"]},
        "player_points",
    ) == "last10"


def test_split_accepts_only_nba() -> None:
    """The league argument is ``nba``. Any other league raises before a fold is scored."""
    assert split_multiseason(pd.DataFrame(_legal_rows())).train.empty is False
    with pytest.raises(MultiseasonError, match="nba"):
        split_multiseason(pd.DataFrame(_legal_rows()), league="wnba")
    foreign = _legal_rows()
    foreign[0]["league"] = "wnba"
    with pytest.raises(MultiseasonError, match="nba"):
        split_multiseason(pd.DataFrame(foreign))


def test_hand_built_spo168_numbers_match_the_committed_results() -> None:
    """A fresh run of the hand-built rows still has the numbers in ``results.md``.

    Validation points MAE is 4 against a baseline of 1, on 2 rows, with no
    last-5 fallback. The one scored test row has model error 10 and baseline
    error 2. Those sentences are the committed synthetic result. This commit
    does not add a stamp to that file.
    """
    result = run_multiseason(pd.DataFrame(_legal_rows()))
    validation = result["provenance"]["mae_vs_last10"]["validation"]["player_points"]
    held_out = result["provenance"]["mae_vs_last10"]["test"]["player_points"]
    assert validation == {
        "mae": 4.0,
        "naive_last10_mae": 1.0,
        "row_count": 2,
        "last5_fallback_row_count": 0,
    }
    assert held_out == {
        "mae": 10.0,
        "naive_last10_mae": 2.0,
        "row_count": 1,
        "last5_fallback_row_count": 0,
    }
    text = (_REPO / "docs/decisions/SPO-168/results.md").read_text(encoding="utf-8")
    assert "Validation MAE is 4" in text
    assert "last-10 MAE on the same two rows is 1" in text
    assert "model MAE is 10" in text
    assert "last-10 MAE is 2" in text


def _strip_stamps(value: object) -> object:
    """Drop clock and command fields. ``margin_chosen`` is kept."""
    if isinstance(value, dict):
        return {
            key: _strip_stamps(item)
            for key, item in value.items()
            if key not in {"recorded_at", "command"}
        }
    if isinstance(value, list):
        return [_strip_stamps(item) for item in value]
    return value


def _without(value: object, key: str) -> object:
    """Return a copy that omits ``key`` at every level."""
    if isinstance(value, dict):
        return {name: _without(item, key) for name, item in value.items() if name != key}
    if isinstance(value, list):
        return [_without(item, key) for item in value]
    return value


def test_spo164_synthetic_files_match_a_fresh_run_except_margin_chosen(tmp_path: Path) -> None:
    """Regenerate the SPO-164 fixture. Stamps may move. The numbers may not.

    ``margin_chosen`` is the one field the current writer adds and the
    committed metrics file does not have. This commit does not change
    ``edge_vs_line.py`` or those files, so that gap is older than 547b725.
    The report text matches with no stamp stripped.
    """
    env = os.environ.copy()
    env["DATABASE_URL"] = ""
    env.pop("ML_DATABASE_URL", None)
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.ml.edge_vs_line",
            "--dataset",
            "tests/fixtures/spo164/dataset.json",
            "--synthetic",
            "--bootstrap-draws",
            "2000",
            "--seed",
            "164",
            "--code-version",
            "95516d0",
            "--out",
            str(tmp_path / "synthetic_metrics.json"),
            "--report",
            str(tmp_path / "synthetic_report.md"),
            "--eligibility-out",
            str(tmp_path / "synthetic_eligibility.json"),
        ],
        cwd=_REPO / "backend",
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    committed_dir = _REPO / "docs/decisions/SPO-164"
    fresh_metrics = json.loads((tmp_path / "synthetic_metrics.json").read_text(encoding="utf-8"))
    committed_metrics = json.loads(
        (committed_dir / "synthetic_metrics.json").read_text(encoding="utf-8")
    )
    assert _without(_strip_stamps(fresh_metrics), "margin_chosen") == _without(
        _strip_stamps(committed_metrics),
        "margin_chosen",
    )
    assert "margin_chosen" not in (committed_dir / "synthetic_metrics.json").read_text(encoding="utf-8")
    assert "margin_chosen" in (tmp_path / "synthetic_metrics.json").read_text(encoding="utf-8")
    fresh_eligibility = json.loads(
        (tmp_path / "synthetic_eligibility.json").read_text(encoding="utf-8")
    )
    committed_eligibility = json.loads(
        (committed_dir / "synthetic_eligibility.json").read_text(encoding="utf-8")
    )
    assert _strip_stamps(fresh_eligibility) == _strip_stamps(committed_eligibility)
    fresh_report = (tmp_path / "synthetic_report.md").read_text(encoding="utf-8")
    committed_report = (committed_dir / "synthetic_report.md").read_text(encoding="utf-8")
    assert fresh_report == committed_report


def test_old_readers_of_the_record_fields() -> None:
    """``naive_last10`` can hold a last-5 mean. The flag still means pure last-10.

    No file under ``frontend/`` or ``scripts/`` reads the new fields.
    ``last10_pregame`` is read by ``multiseason.py`` only. ``_last10_values``
    in the edge study still sums ``*_last_10`` and does not read last-5.
    A reader that treats every ``naive_last10`` as a last-10 mean will
    misread a row whose ``naive_window`` is ``last5``. The scorer does not:
    it counts that row in ``last5_fallback_row_count``.
    """
    row = _points()
    assert row["naive_last10"] == row["pts_last_5"]
    assert row["last10_pregame"] is False
    assert _accepted_baseline_window(row, "player_points") == "last5"

    body = inspect.getsource(_last10_values)
    assert "Last-5 is not used" in body
    assert "last_5" not in body

    readers: list[str] = []
    for path in (_REPO / "backend").rglob("*.py"):
        if "tests" in path.parts:
            continue
        if "last10_pregame" in path.read_text(encoding="utf-8"):
            readers.append(str(path.relative_to(_REPO)))
    assert readers == ["backend/app/ml/multiseason.py"]

    for folder in ("frontend", "scripts"):
        for path in (_REPO / folder).rglob("*"):
            if path.suffix not in {".py", ".ts", ".tsx", ".js", ".jsx"}:
                continue
            blob = path.read_text(encoding="utf-8", errors="ignore")
            for needle in ("naive_last10", "last10_pregame", "naive_window"):
                assert needle not in blob


def test_protocol_and_the_task_summary_name_the_fallback_count() -> None:
    """The plan and the note both say the count is stored per fold and market."""
    protocol = (_REPO / "docs/decisions/SPO-168/protocol.md").read_text(encoding="utf-8")
    summary = (_REPO / "docs/task-summaries/SPO-168-last5-baseline.md").read_text(encoding="utf-8")
    assert "last-5 fallback is stored on each fold and market" in protocol
    assert "last5_fallback_row_count" in summary
    assert "`naive_window` is `last10`, `last5`, or null" in summary
    assert "last10_pregame" in summary
