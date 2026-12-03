"""Provenance in the baseline and ablation JSON, and a named ablation error.

The trainer used to write one fixed command and a permanent PENDING mark.
These tests check the command that was actually passed, a masked DSN, the
git fallback, and the dataset export command. ``render_report`` must name
a missing key instead of raising KeyError.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path

import pytest

import app.ml.train_baseline as train_baseline
from app.ml.ablation_injury import (
    DOCUMENTED_COMMAND as ABLATION_DOCUMENTED_COMMAND,
    AblationError,
    main as ablation_main,
    render_report,
    run_ablation,
)
from app.ml.train_baseline import (
    DOCUMENTED_COMMAND,
    command_from_metadata,
    format_invocation,
    load_dataset,
    main as train_main,
    mask_argv,
    resolve_code_version,
    resolve_dataset_provenance,
    train_and_score,
)

FIXTURE = Path(__file__).parent / "fixtures" / "spo158" / "synthetic_player_games.json"
LINES = Path(__file__).parent / "fixtures" / "spo158" / "synthetic_prop_lines.json"
SECRET = "super-secret-password"
DSN = f"postgresql://ml_user:{SECRET}@db.internal:5432/nba"
REPO_ROOT = Path(__file__).resolve().parents[2]


def _git_missing(*_args: object, **_kwargs: object) -> str:
    raise FileNotFoundError("git is not installed")


def test_library_call_keeps_the_documented_command() -> None:
    """No argv was passed. The JSON keeps the documented example."""
    metrics = train_and_score(load_dataset(FIXTURE), [], seed=158)
    assert metrics["command"] == DOCUMENTED_COMMAND
    assert metrics["ran_against_database"] is False
    assert metrics["dataset_export_command"] is None
    assert metrics["input_from_database_export"] is None
    assert "PENDING" not in str(metrics["real_database_metrics"])
    assert "not known" in str(metrics["real_database_metrics"])
    assert "input file" in str(metrics["dataset_kind_note"])


def test_cli_command_reflects_the_args_and_masks_a_dsn(tmp_path: Path) -> None:
    """The written command is the argv, and the DSN password is not in the file."""
    out = tmp_path / "metrics.json"
    export = f"python -m app.ml.build_dataset --dsn {DSN} --out player_games.parquet"
    argv = [
        "--dataset",
        str(FIXTURE),
        "--lines",
        str(LINES),
        "--out",
        str(out),
        "--code-version",
        "abc1234",
        "--dataset-export-command",
        export,
    ]
    assert train_main(argv) == 0
    metrics = json.loads(out.read_text(encoding="utf-8"))
    text = out.read_text(encoding="utf-8")
    assert metrics["command"] == "python -m app.ml.train_baseline " + shlex.join(
        mask_argv(argv)
    )
    assert metrics["code_version"] == "abc1234"
    assert metrics["input_from_database_export"] is True
    assert "database export" in str(metrics["dataset_kind_note"])
    assert SECRET not in text
    assert SECRET not in str(metrics["command"])
    assert SECRET not in str(metrics["dataset_export_command"])
    assert "***" in str(metrics["command"])
    assert "***" in str(metrics["dataset_export_command"])
    assert "python -m app.ml.build_dataset" in str(metrics["dataset_export_command"])


def test_a_password_flag_value_is_removed_from_the_command() -> None:
    masked = mask_argv(["--dsn", DSN, "--password", SECRET, "--dataset", "rows.json"])
    assert masked == ["--dsn", "***", "--password", "***", "--dataset", "rows.json"]
    assert SECRET not in " ".join(masked)
    # shlex quotes ``***`` so a shell does not treat it as a glob.
    assert format_invocation(
        "app.ml.train_baseline",
        ["--dsn", DSN],
        documented=DOCUMENTED_COMMAND,
    ) == "python -m app.ml.train_baseline " + shlex.join(["--dsn", "***"])


def test_sidecar_command_wins_over_the_cli_option(tmp_path: Path) -> None:
    """The Parquet sidecar command is the one written into the metrics."""
    frame = load_dataset(FIXTURE)
    parquet = tmp_path / "player_games.parquet"
    frame.to_parquet(parquet, index=False)
    recorded = "python -m app.ml.build_dataset --seasons 2023:2025 --out player_games.parquet"
    (tmp_path / "player_games.meta.json").write_text(
        json.dumps({"command": recorded}),
        encoding="utf-8",
    )
    out = tmp_path / "metrics.json"
    argv = [
        "--dataset",
        str(parquet),
        "--out",
        str(out),
        "--code-version",
        "abc1234",
        "--dataset-export-command",
        "python -m app.ml.build_dataset --out from-the-cli.parquet",
    ]
    assert train_main(argv) == 0
    metrics = json.loads(out.read_text(encoding="utf-8"))
    assert metrics["dataset_export_command"] == recorded
    assert metrics["input_from_database_export"] is True
    assert "came from a database export" in str(metrics["real_database_metrics"])


def test_sidecar_argv_and_an_explicit_false_flag(tmp_path: Path) -> None:
    """``argv`` is joined. A boolean on the sidecar wins over that command."""
    argv_only = tmp_path / "argv.parquet"
    argv_only.write_bytes(b"")
    (tmp_path / "argv.meta.json").write_text(
        json.dumps(
            {
                "argv": [
                    "python",
                    "-m",
                    "app.ml.build_dataset",
                    "--dsn",
                    DSN,
                    "--out",
                    "argv.parquet",
                ]
            }
        ),
        encoding="utf-8",
    )
    command, flag = resolve_dataset_provenance(argv_only, cli_export_command="ignored")
    assert flag is True
    assert command == shlex.join(
        ["python", "-m", "app.ml.build_dataset", "--dsn", "***", "--out", "argv.parquet"]
    )
    assert SECRET not in command

    flagged = tmp_path / "flagged.parquet"
    flagged.write_bytes(b"")
    (tmp_path / "flagged.meta.json").write_text(
        json.dumps(
            {
                "command": "python -m app.ml.build_dataset --out flagged.parquet",
                "input_from_database_export": False,
            }
        ),
        encoding="utf-8",
    )
    command, flag = resolve_dataset_provenance(flagged)
    assert flag is False
    assert command == "python -m app.ml.build_dataset --out flagged.parquet"
    assert command_from_metadata({"export_command": "python -m app.ml.build_dataset"}) == (
        "python -m app.ml.build_dataset"
    )
    assert resolve_dataset_provenance(tmp_path / "missing.parquet") == (None, None)


def test_cli_option_is_used_when_the_sidecar_has_no_command(tmp_path: Path) -> None:
    frame = load_dataset(FIXTURE)
    parquet = tmp_path / "player_games.parquet"
    frame.to_parquet(parquet, index=False)
    (tmp_path / "player_games.meta.json").write_text(
        json.dumps({"row_count": 17, "git_head": "unknown"}),
        encoding="utf-8",
    )
    out = tmp_path / "metrics.json"
    export = "python -m app.ml.build_dataset --seasons 2024:2025 --out player_games.parquet"
    assert train_main(
        [
            "--dataset",
            str(parquet),
            "--out",
            str(out),
            "--code-version",
            "abc1234",
            "--dataset-export-command",
            export,
        ]
    ) == 0
    metrics = json.loads(out.read_text(encoding="utf-8"))
    assert metrics["dataset_export_command"] == export
    assert metrics["input_from_database_export"] is True


def test_explicit_false_on_the_sidecar_is_written(tmp_path: Path) -> None:
    """A sidecar boolean false is stored, and the note does not say PENDING."""
    dataset = tmp_path / "rows.json"
    dataset.write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "rows.json.meta.json").write_text(
        json.dumps({"input_from_database_export": False}),
        encoding="utf-8",
    )
    out = tmp_path / "metrics.json"
    assert train_main(
        ["--dataset", str(dataset), "--out", str(out), "--code-version", "abc1234"]
    ) == 0
    metrics = json.loads(out.read_text(encoding="utf-8"))
    assert metrics["ran_against_database"] is False
    assert metrics["input_from_database_export"] is False
    assert metrics["dataset_export_command"] is None
    assert "did not come from a database export" in str(metrics["real_database_metrics"])
    assert "did not come from a database export" in str(metrics["dataset_kind_note"])
    assert "PENDING" not in out.read_text(encoding="utf-8")


def test_code_version_uses_git_and_falls_back_when_git_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    completed = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode == 0 and completed.stdout.strip():
        assert resolve_code_version(None) == completed.stdout.strip()
    else:
        assert resolve_code_version(None) == "unknown"

    monkeypatch.setattr(train_baseline.subprocess, "check_output", _git_missing)
    assert resolve_code_version(None) == "unknown"
    assert resolve_code_version("  kept  ") == "unknown"

    out = tmp_path / "metrics.json"
    assert train_main(
        ["--dataset", str(FIXTURE), "--out", str(out)]
    ) == 0
    metrics = json.loads(out.read_text(encoding="utf-8"))
    assert metrics["code_version"] == "unknown"


def test_a_non_sha_from_git_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    def bad_sha(*_args: object, **_kwargs: object) -> str:
        return "HEAD\n"

    monkeypatch.setattr(train_baseline.subprocess, "check_output", bad_sha)
    assert resolve_code_version(None) == "unknown"


def test_ablation_command_and_code_version_follow_the_argv(tmp_path: Path) -> None:
    out = tmp_path / "ablation.json"
    argv = [
        "--dataset",
        str(FIXTURE),
        "--out",
        str(out),
        "--code-version",
        "abc1234",
    ]
    assert ablation_main(argv) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["command"] == "python -m app.ml.ablation_injury " + shlex.join(argv)
    assert payload["code_version"] == "abc1234"
    assert payload["ran_against_database"] is False
    assert SECRET not in out.read_text(encoding="utf-8")


def test_ablation_library_call_keeps_the_documented_command() -> None:
    payload = run_ablation(
        load_dataset(FIXTURE),
        None,
        [],
        seed=158,
        code_version="library",
    )
    assert payload["command"] == ABLATION_DOCUMENTED_COMMAND
    assert payload["code_version"] == "unknown"


def _report_payload() -> dict[str, object]:
    return {
        "official_coverage": {"rows_with_any_official_value": 1, "validation_rows": 2},
        "recommendation": "keep the baseline",
        "pinball_note": "q=0.5 only",
        "scored_row_count": 3,
        "scored_row_rule": "shared rows",
        "arms": {
            "no_official": {
                "status": "measured",
                "official_coverage_rows": 1,
                "validation_rows": 2,
                "markets": {
                    "player_points": {
                        "task": "regression",
                        "mae": 1.5,
                        "mae_row_count": 3,
                        "pinball": 0.75,
                        "pinball_row_count": 3,
                    }
                },
            }
        },
    }


def test_render_report_names_a_missing_key() -> None:
    """A missing key is AblationError, not a bare KeyError."""
    with pytest.raises(AblationError, match="'official_coverage'") as missing_coverage:
        render_report({})
    assert not isinstance(missing_coverage.value, KeyError)

    with pytest.raises(AblationError, match="'recommendation'"):
        render_report(
            {"official_coverage": {"rows_with_any_official_value": 0, "validation_rows": 1}}
        )

    with pytest.raises(AblationError, match="'rows_with_any_official_value'"):
        render_report(
            {
                "official_coverage": {"validation_rows": 1},
                "recommendation": "keep",
                "pinball_note": "n",
                "scored_row_count": 0,
                "scored_row_rule": "r",
                "arms": {},
            }
        )

    payload = _report_payload()
    arms = payload["arms"]
    assert isinstance(arms, dict)
    arm = arms["no_official"]
    assert isinstance(arm, dict)
    del arm["status"]
    with pytest.raises(AblationError, match="'status'"):
        render_report(payload)


def test_render_report_still_renders_a_complete_payload() -> None:
    text = render_report(_report_payload())
    assert "keep the baseline" in text
    assert "Official coverage: 1 of 2 validation rows" in text
    assert "no_official player_points MAE 1.5 on 3 rows" in text
    assert "pinball q=0.5 0.75 on 3 rows" in text
