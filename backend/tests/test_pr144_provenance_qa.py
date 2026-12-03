"""QA for the SPO-159 provenance fields on PR 144.

These tests exercise ``mask_argv``, ``format_invocation``, ``resolve_code_version``,
the dataset sidecar, and ``_required_key``. A test whose name starts with
``test_leak_`` or ``test_bug_`` is expected to fail on the current code: the
assertion is the secure behaviour, and a failure is a finding.

Sentinels in this file are fake. Nothing here is a live credential.
Run from ``backend/``::

    python -m pytest tests/test_pr144_provenance_qa.py -q
"""

from __future__ import annotations

import json
import shlex
import subprocess
import time
from pathlib import Path

import pytest

import app.ml.train_baseline as train_baseline
from app.ml.ablation_injury import (
    AblationError,
    _required_key,
    main as ablation_main,
    render_report,
)
from app.ml.train_baseline import (
    DOCUMENTED_COMMAND,
    _stored_export_command,
    command_from_metadata,
    dataset_kind_note,
    dataset_sidecar_path,
    format_invocation,
    load_dataset,
    main as train_main,
    mask_argv,
    read_sidecar_metadata,
    real_database_metrics_text,
    resolve_code_version,
    resolve_dataset_provenance,
    train_and_score,
)

FIXTURE = Path(__file__).parent / "fixtures" / "spo158" / "synthetic_player_games.json"
LINES = Path(__file__).parent / "fixtures" / "spo158" / "synthetic_prop_lines.json"

# Distinct fake secrets so a failure can name which input survived.
URL_PASSWORD = "qa-url-sentinel"
FLAG_PASSWORD = "qa-flag-sentinel"
DB_PASSWORD = "qa-dbpw-sentinel"
ENV_PASSWORD = "qa-env-sentinel"
BROKEN = "qa-broken-sidecar-sentinel"

# Phrases that would mean this process queried a database.
_QUERY_CLAIMS = (
    "queried a database",
    "queried the database",
    "connected to a database",
    "connected to the database",
    "ran against a database",
    "ran against the database",
    "opened a database",
)

_REAL_TEXT = {
    True: (
        "Scored from the input file. This process did not query a database. "
        "That file came from a database export."
    ),
    False: (
        "Scored from the input file. This process did not query a database. "
        "That file did not come from a database export."
    ),
    None: (
        "Scored from the input file. This process did not query a database. "
        "Whether that file came from a database export is not known."
    ),
}
_NOTE_TEXT = {
    True: (
        "Numbers in this file come from the input file. "
        "This process did not query a database. "
        "The input file came from a database export."
    ),
    False: (
        "Numbers in this file come from the input file. "
        "This process did not query a database. "
        "The input file did not come from a database export."
    ),
    None: (
        "Numbers in this file come from the input file. "
        "This process did not query a database. "
        "It is not known whether the input file came from a database export."
    ),
}
_ABLATION_NOTE = (
    "Numbers come from the rows passed to this command. "
    "This process did not query a database."
)


def _url(password: str, scheme: str = "postgresql") -> str:
    """A DSN whose only secret is ``password``. The host is not a secret."""
    return f"{scheme}://ml_user:{password}@db.internal:5432/nba"


def _query_url(password: str, key: str = "password") -> str:
    """A DSN with the secret in the query string, not in the userinfo."""
    return (
        f"postgresql://ml_user@db.internal:5432/nba?{key}={password}&sslmode=require"
    )


def _assert_honest(text: str) -> None:
    """The sentence admits no database query. ``ran_against_database`` stays false."""
    assert "did not query a database" in text
    for claim in _QUERY_CLAIMS:
        assert claim not in text


def _leaked(pairs: list[tuple[str, str, str]]) -> list[str]:
    """Return the case names whose secret still appears in the output.

    ``pairs`` is ``(case name, secret, output)``. The names are what a failure
    prints. The secret value is not included in the returned list.
    """
    found: list[str] = []
    for name, secret, output in pairs:
        if secret in output:
            found.append(name)
    return found


def _write_meta(dataset: Path, payload: str) -> None:
    """Write ``payload`` to the sidecar path this trainer actually reads."""
    dataset_sidecar_path(dataset).write_text(payload, encoding="utf-8")


def _git_script(directory: Path, body: str) -> Path:
    """Install a fake ``git`` executable and return its directory."""
    bindir = directory / "bin"
    bindir.mkdir()
    git = bindir / "git"
    git.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    git.chmod(0o755)
    return bindir


# ---------------------------------------------------------------------------
# mask_argv / format_invocation
# ---------------------------------------------------------------------------


def test_dsn_separated_and_equals_forms_are_masked() -> None:
    """``--dsn VALUE`` and ``--dsn=VALUE`` both drop the value, URL or not."""
    url = _url(URL_PASSWORD)
    assert mask_argv(["--dsn", url]) == ["--dsn", "***"]
    assert mask_argv(["--dsn", FLAG_PASSWORD]) == ["--dsn", "***"]
    assert mask_argv([f"--dsn={url}"]) == ["--dsn=***"]
    assert mask_argv([f"--dsn={FLAG_PASSWORD}"]) == ["--dsn=***"]
    assert mask_argv(["--DSN", FLAG_PASSWORD]) == ["--DSN", "***"]
    text = format_invocation(
        "app.ml.train_baseline",
        ["--dsn", url, f"--dsn={FLAG_PASSWORD}"],
        documented=DOCUMENTED_COMMAND,
    )
    assert URL_PASSWORD not in text
    assert FLAG_PASSWORD not in text
    assert text.startswith("python -m app.ml.train_baseline ")


def test_password_and_db_password_flags_are_masked() -> None:
    """``--password`` and ``--db-password`` hide the next token and the ``=`` form."""
    assert mask_argv(["--password", FLAG_PASSWORD, "--dataset", "rows.json"]) == [
        "--password",
        "***",
        "--dataset",
        "rows.json",
    ]
    assert mask_argv([f"--password={FLAG_PASSWORD}", "--dataset", "rows.json"]) == [
        "--password=***",
        "--dataset",
        "rows.json",
    ]
    assert mask_argv(["--db-password", DB_PASSWORD]) == ["--db-password", "***"]
    assert mask_argv([f"--db-password={DB_PASSWORD}"]) == ["--db-password=***"]
    assert mask_argv(["--Database-Password", DB_PASSWORD]) == [
        "--Database-Password",
        "***",
    ]
    assert mask_argv(["--database-password", DB_PASSWORD]) == [
        "--database-password",
        "***",
    ]
    joined = " ".join(
        mask_argv(
            [
                "--passwd",
                FLAG_PASSWORD,
                "--pwd",
                DB_PASSWORD,
                "--secret",
                ENV_PASSWORD,
            ]
        )
    )
    assert FLAG_PASSWORD not in joined
    assert DB_PASSWORD not in joined
    assert ENV_PASSWORD not in joined


def test_a_secret_flag_with_no_value_is_the_last_token() -> None:
    """A trailing ``--password`` or ``--dsn`` has no value to read and must not raise."""
    assert mask_argv(["--dataset", "rows.json", "--password"]) == [
        "--dataset",
        "rows.json",
        "--password",
    ]
    assert mask_argv(["--dsn"]) == ["--dsn"]
    assert mask_argv(["--db-password"]) == ["--db-password"]
    # The value itself is the last token. It is still masked.
    assert mask_argv(["--dataset", "rows.json", "--password", FLAG_PASSWORD]) == [
        "--dataset",
        "rows.json",
        "--password",
        "***",
    ]
    assert mask_argv([f"--dsn={FLAG_PASSWORD}"]) == ["--dsn=***"]
    assert FLAG_PASSWORD not in " ".join(mask_argv([f"--password={FLAG_PASSWORD}"]))


def test_url_passwords_in_positional_args_and_out_paths_are_masked() -> None:
    """A ``user:password@host`` URL is masked when it is not the value of a secret flag."""
    url = _url(URL_PASSWORD)
    positional = mask_argv([url])
    assert positional == ["postgresql://ml_user:***@db.internal:5432/nba"]
    out_path = f"/tmp/exports/{url}/metrics.json"
    masked_out = mask_argv(["--out", out_path])
    assert masked_out[0] == "--out"
    assert URL_PASSWORD not in masked_out[1]
    assert "***" in masked_out[1]
    assert masked_out[1].endswith("/metrics.json")
    equals_out = mask_argv([f"--out={out_path}"])
    assert URL_PASSWORD not in equals_out[0]
    dataset = mask_argv(["--dataset", f"/data/{url}/rows.parquet"])
    assert URL_PASSWORD not in dataset[1]
    jdbc = mask_argv([f"jdbc:{url}"])
    assert URL_PASSWORD not in jdbc[0]
    assert "jdbc:" in jdbc[0]


def test_postgresql_asyncpg_and_query_password_are_masked() -> None:
    """``postgresql+asyncpg://`` and ``?password=`` lose the password and keep the rest."""
    asyncpg = _url(URL_PASSWORD, "postgresql+asyncpg")
    masked_async = mask_argv([asyncpg])[0]
    assert masked_async == "postgresql+asyncpg://ml_user:***@db.internal:5432/nba"
    assert URL_PASSWORD not in masked_async
    query = mask_argv([_query_url(FLAG_PASSWORD)])[0]
    assert query == (
        "postgresql://ml_user@db.internal:5432/nba?password=***&sslmode=require"
    )
    assert FLAG_PASSWORD not in query
    both = mask_argv(
        [
            "postgresql://ml_user:"
            f"{URL_PASSWORD}@db.internal:5432/nba?password={FLAG_PASSWORD}&sslmode=require"
        ]
    )[0]
    assert URL_PASSWORD not in both
    assert FLAG_PASSWORD not in both
    assert "sslmode=require" in both
    export = (
        f"--dataset-export-command=python -m app.ml.build_dataset --dsn {asyncpg}"
    )
    assert URL_PASSWORD not in mask_argv([export])[0]


def test_database_url_env_keeps_the_name_and_masks_the_value() -> None:
    """The env-var name ``DATABASE_URL`` stays. The password inside the URL does not."""
    token = f"DATABASE_URL={_url(URL_PASSWORD)}"
    masked = mask_argv([token])[0]
    assert masked.startswith("DATABASE_URL=")
    assert URL_PASSWORD not in masked
    assert "db.internal" in masked
    command = (
        f"DATABASE_URL={_url(URL_PASSWORD)} python -m app.ml.build_dataset --out rows.parquet"
    )
    stored = command_from_metadata({"command": command})
    assert stored is not None
    assert stored.startswith("DATABASE_URL=")
    assert URL_PASSWORD not in stored
    assert "DATABASE_URL" in stored


def test_password_equals_env_value_is_masked() -> None:
    """``PASSWORD=<secret>`` is a value. The name stays and the value does not."""
    masked = mask_argv([f"PASSWORD={FLAG_PASSWORD}"])[0]
    assert masked.startswith("PASSWORD=")
    assert FLAG_PASSWORD not in masked
    exported = mask_argv([f"export PASSWORD={DB_PASSWORD}"])[0]
    assert "PASSWORD=" in exported
    assert DB_PASSWORD not in exported


def test_sidecar_argv_password_flags_are_masked() -> None:
    """A sidecar ``argv`` list is masked flag-by-flag, then stored."""
    command = command_from_metadata(
        {
            "argv": [
                "python",
                "-m",
                "app.ml.build_dataset",
                "--dsn",
                _url(URL_PASSWORD),
                "--password",
                FLAG_PASSWORD,
                "--db-password",
                DB_PASSWORD,
                "--out",
                f"/tmp/{_url(URL_PASSWORD, 'postgresql+asyncpg')}/rows.parquet",
            ]
        }
    )
    assert command is not None
    assert URL_PASSWORD not in command
    assert FLAG_PASSWORD not in command
    assert DB_PASSWORD not in command
    assert "***" in command
    assert "app.ml.build_dataset" in command


def test_sidecar_command_string_url_is_masked() -> None:
    """A URL inside a sidecar command string loses its password."""
    command = command_from_metadata(
        {
            "command": (
                "python -m app.ml.build_dataset --dsn "
                f"{_url(URL_PASSWORD, 'postgresql+asyncpg')} --out rows.parquet"
            )
        }
    )
    assert command is not None
    assert URL_PASSWORD not in command
    assert "postgresql+asyncpg://ml_user:***@" in command
    quoted = command_from_metadata(
        {"export_command": f"python -m app.ml.build_dataset --dsn '{_url(FLAG_PASSWORD)}'"}
    )
    assert quoted is not None
    assert FLAG_PASSWORD not in quoted


def test_format_invocation_without_argv_returns_the_documented_command() -> None:
    """``argv is None`` is a library call. The documented example is stored as given."""
    assert (
        format_invocation(
            "app.ml.train_baseline",
            None,
            documented=DOCUMENTED_COMMAND,
        )
        == DOCUMENTED_COMMAND
    )


def test_empty_argv_is_a_real_invocation() -> None:
    """An empty list is a real run with no arguments, not the documented example."""
    assert (
        format_invocation(
            "app.ml.train_baseline",
            [],
            documented=DOCUMENTED_COMMAND,
        )
        == "python -m app.ml.train_baseline"
    )


def test_format_invocation_masks_a_url_in_the_module_slot() -> None:
    """The joined command is redacted again, so a URL in the module slot is masked.

    Production callers pass a fixed module name. This locks the final
    ``redact_secrets`` call, which ``mask_argv`` does not see.
    """
    text = format_invocation(_url(URL_PASSWORD), [], documented=DOCUMENTED_COMMAND)
    assert URL_PASSWORD not in text
    assert "***" in text


def test_ablation_command_string_masks_flags_and_urls() -> None:
    """``ablation_injury`` stores ``format_invocation`` in its ``command`` field."""
    argv = [
        "--dataset",
        "rows.json",
        "--dsn",
        _url(URL_PASSWORD),
        f"--dsn={FLAG_PASSWORD}",
        "--password",
        FLAG_PASSWORD,
        "--db-password",
        DB_PASSWORD,
        "--out",
        f"/tmp/{_url(URL_PASSWORD, 'postgresql+asyncpg')}/out.json",
        "--code-version",
        _url(ENV_PASSWORD),
    ]
    text = format_invocation(
        "app.ml.ablation_injury",
        argv,
        documented="fallback-must-not-be-used",
    )
    assert text.startswith("python -m app.ml.ablation_injury ")
    assert "fallback-must-not-be-used" not in text
    assert _leaked(
        [
            ("url", URL_PASSWORD, text),
            ("equals-dsn", FLAG_PASSWORD, text),
            ("db-password", DB_PASSWORD, text),
            ("code-version-url", ENV_PASSWORD, text),
        ]
    ) == []


def test_stored_export_command_masks_a_url() -> None:
    """The metrics dict redacts an export command again before it is stored."""
    stored = _stored_export_command(
        f"python -m app.ml.build_dataset --dsn {_url(URL_PASSWORD)} --out rows.parquet"
    )
    assert stored is not None
    assert URL_PASSWORD not in stored
    assert _stored_export_command("   ") is None
    assert _stored_export_command(None) is None


# ---------------------------------------------------------------------------
# Sidecar precedence and malformed files
# ---------------------------------------------------------------------------


def test_sidecar_path_matches_the_dataset_suffix() -> None:
    """Parquet replaces the suffix. Any other file appends ``.meta.json``."""
    assert dataset_sidecar_path(Path("player_games.parquet")) == Path(
        "player_games.meta.json"
    )
    assert dataset_sidecar_path(Path("rows.json")) == Path("rows.json.meta.json")


def test_export_command_key_order_and_blank_values() -> None:
    """First non-blank string wins: dataset_export_command, command, export_command, argv."""
    primary = "python -m app.ml.build_dataset --out from-primary.parquet"
    result = command_from_metadata(
        {
            "dataset_export_command": primary,
            "command": f"--password {FLAG_PASSWORD}",
            "export_command": f"--db-password {DB_PASSWORD}",
            "argv": ["--password", ENV_PASSWORD],
        }
    )
    assert result == primary
    assert FLAG_PASSWORD not in (result or "")
    assert DB_PASSWORD not in (result or "")
    assert ENV_PASSWORD not in (result or "")

    from_command = "python -m app.ml.build_dataset --out from-command.parquet"
    assert (
        command_from_metadata(
            {"dataset_export_command": "  \n", "command": from_command}
        )
        == from_command
    )
    from_export = "python -m app.ml.build_dataset --out from-export.parquet"
    assert (
        command_from_metadata(
            {
                "dataset_export_command": "",
                "command": " ",
                "export_command": from_export,
                "argv": ["from-argv"],
            }
        )
        == from_export
    )
    from_argv = command_from_metadata(
        {
            "command": " ",
            "argv": [
                "python",
                "-m",
                "app.ml.build_dataset",
                "--dsn",
                _url(URL_PASSWORD),
            ],
        }
    )
    assert from_argv is not None
    assert URL_PASSWORD not in from_argv
    assert command_from_metadata({"argv": []}) is None
    assert command_from_metadata({"argv": f"--password {FLAG_PASSWORD}"}) is None
    partial = command_from_metadata(
        {"argv": ["python", "--password", FLAG_PASSWORD, 1]}
    )
    assert partial is None


def test_sidecar_string_wins_over_the_cli_and_drops_the_cli_secret(tmp_path: Path) -> None:
    """The sidecar command is stored. A secret that appears only on the CLI is not."""
    dataset = tmp_path / "player_games.parquet"
    dataset.write_bytes(b"")
    recorded = "python -m app.ml.build_dataset --out player_games.parquet"
    _write_meta(dataset, json.dumps({"command": recorded}))
    command, flag = resolve_dataset_provenance(
        dataset,
        cli_export_command=f"python -m app.ml.build_dataset --password {FLAG_PASSWORD}",
    )
    assert command == recorded
    assert flag is True
    assert FLAG_PASSWORD not in (command or "")


def test_cli_export_command_url_is_masked_when_the_sidecar_is_missing(
    tmp_path: Path,
) -> None:
    """No sidecar: ``--dataset-export-command`` is used, and its URL password is masked."""
    dataset = tmp_path / "missing.parquet"
    command, flag = resolve_dataset_provenance(
        dataset,
        cli_export_command=(
            f"python -m app.ml.build_dataset --dsn {_url(URL_PASSWORD)} --out rows.parquet"
        ),
    )
    assert flag is True
    assert command is not None
    assert URL_PASSWORD not in command
    assert "***" in command
    assert resolve_dataset_provenance(dataset, cli_export_command="  \n") == (None, None)
    assert resolve_dataset_provenance(dataset) == (None, None)


def test_explicit_false_beats_a_command(tmp_path: Path) -> None:
    """A boolean false on the sidecar stays false even when a command was recorded."""
    dataset = tmp_path / "rows.json"
    dataset.write_text("{}", encoding="utf-8")
    _write_meta(
        dataset,
        json.dumps(
            {
                "command": "python -m app.ml.build_dataset --out rows.parquet",
                "input_from_database_export": False,
            }
        ),
    )
    command, flag = resolve_dataset_provenance(dataset)
    assert command == "python -m app.ml.build_dataset --out rows.parquet"
    assert flag is False


def test_unknown_provenance_is_not_stored_as_false(tmp_path: Path) -> None:
    """No command and no boolean is unknown, which is not the same as false."""
    dataset = tmp_path / "rows.json"
    dataset.write_text("{}", encoding="utf-8")
    _write_meta(dataset, json.dumps({"row_count": 4}))
    assert resolve_dataset_provenance(dataset) == (None, None)
    _write_meta(dataset, json.dumps({"input_from_database_export": True}))
    assert resolve_dataset_provenance(dataset) == (None, True)


def test_malformed_or_wrong_type_sidecar_is_ignored(tmp_path: Path) -> None:
    """Bad JSON or a non-object does not raise, and its text is not copied into the command."""
    dataset = tmp_path / "rows.json"
    dataset.write_text("{}", encoding="utf-8")
    assert dataset_sidecar_path(dataset) == tmp_path / "rows.json.meta.json"
    wrong_name = tmp_path / "rows.meta.json"
    wrong_name.write_text(
        json.dumps({"command": f"--password {BROKEN}"}),
        encoding="utf-8",
    )
    bodies = [
        "{not json " + BROKEN,
        json.dumps([BROKEN, "--password", FLAG_PASSWORD]),
        json.dumps(f"--password {FLAG_PASSWORD}"),
        json.dumps(5),
        "null",
        "true",
        "",
    ]
    cli = f"python -m app.ml.build_dataset --dsn {_url(URL_PASSWORD)} --out rows.parquet"
    for body in bodies:
        _write_meta(dataset, body)
        assert read_sidecar_metadata(dataset) is None
        command, flag = resolve_dataset_provenance(dataset, cli_export_command=cli)
        assert read_sidecar_metadata(dataset) is None
        assert command is not None
        assert BROKEN not in command
        assert FLAG_PASSWORD not in command
        assert URL_PASSWORD not in command
        assert flag is True

    _write_meta(
        dataset,
        json.dumps(
            {
                "command": {"secret": BROKEN},
                "dataset_export_command": 12,
                "export_command": "python -m app.ml.build_dataset --out from-export.parquet",
            }
        ),
    )
    command, flag = resolve_dataset_provenance(
        dataset,
        cli_export_command=f"--password {FLAG_PASSWORD}",
    )
    assert command == "python -m app.ml.build_dataset --out from-export.parquet"
    assert flag is True
    assert BROKEN not in (command or "")
    assert FLAG_PASSWORD not in (command or "")

    meta_dir = dataset_sidecar_path(dataset)
    meta_dir.unlink()
    meta_dir.mkdir()
    assert read_sidecar_metadata(dataset) is None
    meta_dir.rmdir()
    meta_dir.write_text("{}\n", encoding="utf-8")
    meta_dir.chmod(0)
    try:
        assert read_sidecar_metadata(dataset) is None
    finally:
        meta_dir.chmod(0o644)


def test_malformed_sidecar_does_not_stop_training(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Training still runs when the sidecar is not a JSON object. The CLI URL is masked."""
    dataset = tmp_path / "rows.json"
    dataset.write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    _write_meta(dataset, "{not-json " + BROKEN)
    out = tmp_path / "metrics.json"
    cli = f"python -m app.ml.build_dataset --dsn {_url(URL_PASSWORD)} --out rows.parquet"
    assert (
        train_main(
            [
                "--dataset",
                str(dataset),
                "--out",
                str(out),
                "--code-version",
                "abc1234",
                "--dataset-export-command",
                cli,
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    text = out.read_text(encoding="utf-8") + captured.out + captured.err
    metrics = json.loads(out.read_text(encoding="utf-8"))
    assert BROKEN not in text
    assert URL_PASSWORD not in text
    assert metrics["ran_against_database"] is False
    assert metrics["input_from_database_export"] is True
    assert metrics["code_version"] == "abc1234"
    assert metrics["dataset_export_command"] is not None
    assert "build_dataset" in str(metrics["dataset_export_command"])
    _assert_honest(str(metrics["real_database_metrics"]))
    _assert_honest(str(metrics["dataset_kind_note"]))
    assert metrics["real_database_metrics"] == _REAL_TEXT[True]
    assert metrics["dataset_kind_note"] == _NOTE_TEXT[True]


# ---------------------------------------------------------------------------
# code_version
# ---------------------------------------------------------------------------


def test_code_version_uses_the_real_short_sha() -> None:
    """A normal checkout stores ``git rev-parse --short HEAD``."""
    completed = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=train_baseline._REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert completed.returncode == 0
    sha = completed.stdout.strip()
    assert sha
    assert resolve_code_version(None) == sha


def test_code_version_override_beats_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """``--code-version`` is stripped and kept, including when it is not a SHA.

    Blank override falls through to git. Git is broken in this test, so the
    fall-through result is ``unknown`` rather than the blank string.
    """

    def other_sha(*_args: object, **_kwargs: object) -> str:
        return "deadbee\n"

    monkeypatch.setattr(train_baseline.subprocess, "check_output", other_sha)
    assert resolve_code_version("  abc1234  ") == "abc1234"
    assert resolve_code_version("not-a-sha") == "not-a-sha"

    def missing(*_args: object, **_kwargs: object) -> str:
        raise FileNotFoundError("git is not installed")

    monkeypatch.setattr(train_baseline.subprocess, "check_output", missing)
    assert resolve_code_version("   ") == "unknown"
    assert resolve_code_version("") == "unknown"
    assert resolve_code_version(None) == "unknown"


def test_code_version_is_unknown_when_git_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``FileNotFoundError`` from a missing git binary becomes ``unknown``."""

    def missing(*_args: object, **_kwargs: object) -> str:
        raise FileNotFoundError("git is not installed")

    monkeypatch.setattr(train_baseline.subprocess, "check_output", missing)
    assert resolve_code_version(None) == "unknown"

    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setattr(train_baseline.subprocess, "check_output", subprocess.check_output)
    monkeypatch.setenv("PATH", str(empty))
    assert resolve_code_version(None) == "unknown"


def test_code_version_is_unknown_outside_a_git_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory that is not a repository is ``unknown``, not an exception.

    ``GIT_CEILING_DIRECTORIES`` stops git from walking into a parent checkout
    when the test directory lives under one.
    """
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setattr(train_baseline, "_REPO_ROOT", tmp_path)
    assert resolve_code_version(None) == "unknown"


def test_code_version_is_unknown_when_git_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-zero git status is ``unknown``. This fake git exits 3."""
    bindir = _git_script(tmp_path, "echo fatal: boom >&2\nexit 3")
    monkeypatch.setenv("PATH", str(bindir))
    assert resolve_code_version(None) == "unknown"

    def failed(*_args: object, **_kwargs: object) -> str:
        raise subprocess.CalledProcessError(128, ["git", "rev-parse", "--short", "HEAD"])

    monkeypatch.setattr(train_baseline.subprocess, "check_output", failed)
    assert resolve_code_version(None) == "unknown"


def test_code_version_is_unknown_when_git_prints_a_non_sha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exit 0 with a non-hex or empty answer is ``unknown``."""

    def non_hex(*_args: object, **_kwargs: object) -> str:
        return "not-a-sha\n"

    monkeypatch.setattr(train_baseline.subprocess, "check_output", non_hex)
    assert resolve_code_version(None) == "unknown"

    def empty(*_args: object, **_kwargs: object) -> str:
        return "\n"

    monkeypatch.setattr(train_baseline.subprocess, "check_output", empty)
    assert resolve_code_version(None) == "unknown"


def test_code_version_returns_unknown_when_git_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git that sleeps is cut off. The call returns ``unknown`` instead of waiting.

    The fake git sleeps for 30 seconds. ``resolve_code_version`` passes
    ``timeout=5`` and catches ``TimeoutExpired``. A build that drops the
    timeout fails the upper bound after 30 seconds; it does not hang the
    suite past that.
    """
    bindir = _git_script(tmp_path, "exec /bin/sleep 30")
    monkeypatch.setenv("PATH", str(bindir))
    started = time.monotonic()
    assert resolve_code_version(None) == "unknown"
    elapsed = time.monotonic() - started
    assert elapsed >= 4
    assert elapsed < 15


# ---------------------------------------------------------------------------
# Honest status text
# ---------------------------------------------------------------------------


def test_status_text_does_not_claim_a_query() -> None:
    """Each provenance flag has one sentence, and none of them say we queried."""
    for flag in (True, False, None):
        real = real_database_metrics_text(flag)
        note = dataset_kind_note(flag)
        assert real == _REAL_TEXT[flag]
        assert note == _NOTE_TEXT[flag]
        _assert_honest(real)
        _assert_honest(note)
    _assert_honest(_ABLATION_NOTE)


def test_scored_metrics_never_claim_a_query() -> None:
    """The dict that is written keeps ``ran_against_database`` false for every flag.

    Explicit false stays false when an export command is also stored. A URL in
    that command is masked. Unknown stays unknown, not false.
    """
    frame = load_dataset(FIXTURE)
    cases: list[tuple[bool | None, str | None, bool | None]] = [
        (None, None, None),
        (None, "python -m app.ml.build_dataset --out rows.parquet", True),
        (False, "python -m app.ml.build_dataset --out rows.parquet", False),
        (
            True,
            f"python -m app.ml.build_dataset --dsn {_url(URL_PASSWORD)}",
            True,
        ),
    ]
    for flag, export, expected in cases:
        metrics = train_and_score(
            frame,
            [],
            seed=158,
            code_version="abc1234",
            dataset_export_command=export,
            input_from_database_export=flag,
        )
        assert metrics["ran_against_database"] is False
        assert metrics["input_from_database_export"] is expected
        assert metrics["code_version"] == "abc1234"
        assert metrics["real_database_metrics"] == _REAL_TEXT[expected]
        assert metrics["dataset_kind_note"] == _NOTE_TEXT[expected]
        blob = json.dumps(metrics)
        assert URL_PASSWORD not in blob
        _assert_honest(str(metrics["real_database_metrics"]))
        _assert_honest(str(metrics["dataset_kind_note"]))


def test_ablation_command_field_masks_a_url(tmp_path: Path) -> None:
    """The ablation JSON command masks a URL in ``--out`` and does not claim a query."""
    out_arg = f"{tmp_path}/sub/{_url(URL_PASSWORD)}/ablation.json"
    argv = [
        "--dataset",
        str(FIXTURE),
        "--out",
        out_arg,
        "--code-version",
        "abc1234",
    ]
    assert ablation_main(argv) == 0
    written = list(tmp_path.rglob("ablation.json"))
    assert len(written) == 1
    file_text = written[0].read_text(encoding="utf-8")
    payload = json.loads(file_text)
    assert URL_PASSWORD not in file_text
    assert payload["ran_against_database"] is False
    assert payload["code_version"] == "abc1234"
    assert str(payload["command"]).startswith("python -m app.ml.ablation_injury ")
    assert payload["dataset_kind_note"] == _ABLATION_NOTE
    assert "PENDING" not in file_text
    _assert_honest(str(payload["dataset_kind_note"]))


# ---------------------------------------------------------------------------
# _required_key
# ---------------------------------------------------------------------------


def _report_payload() -> dict[str, object]:
    """A minimal ablation report. ``render_report`` reads these keys by name."""
    return {
        "official_coverage": {
            "rows_with_any_official_value": 1,
            "validation_rows": 2,
        },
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


def test_required_key_names_a_missing_key() -> None:
    """A missing top-level key raises ``AblationError`` and the message names the key."""
    with pytest.raises(AblationError) as missing:
        _required_key({}, "official_coverage", "payload")
    assert str(missing.value) == "payload is missing key 'official_coverage'"
    assert not isinstance(missing.value, KeyError)
    assert _required_key({"mae": 1.5}, "mae", "no_official player_points") == 1.5


def test_required_key_names_a_missing_nested_key() -> None:
    """A key missing one level down is named, including through ``render_report``."""
    with pytest.raises(AblationError) as missing:
        _required_key(
            {"validation_rows": 2},
            "rows_with_any_official_value",
            "official_coverage",
        )
    assert (
        str(missing.value)
        == "official_coverage is missing key 'rows_with_any_official_value'"
    )
    assert not isinstance(missing.value, KeyError)

    payload = _report_payload()
    arms = payload["arms"]
    assert isinstance(arms, dict)
    arm = arms["no_official"]
    assert isinstance(arm, dict)
    markets = arm["markets"]
    assert isinstance(markets, dict)
    block = markets["player_points"]
    assert isinstance(block, dict)
    del block["pinball"]
    with pytest.raises(AblationError) as nested:
        render_report(payload)
    assert str(nested.value) == "no_official player_points is missing key 'pinball'"


# ---------------------------------------------------------------------------
# Inputs that still leak, and sidecar cases that do not follow the docstring
# ---------------------------------------------------------------------------


def test_leak_password_flags_inside_a_command_string() -> None:
    """``--password VALUE`` inside one string is not a separate argv token.

    Secret flags are masked when they are their own argv elements. A command
    string stored on the sidecar, or passed as ``--dataset-export-command``,
    is one element. The password after a space survives.
    """
    export = (
        f"PGPASSWORD={ENV_PASSWORD} python -m app.ml.build_dataset "
        f"--password {FLAG_PASSWORD} --db-password {DB_PASSWORD} "
        f"--dsn {_url(URL_PASSWORD)} --out rows.parquet"
    )
    outputs = {
        "argv": " ".join(mask_argv(["--dataset-export-command", export])),
        "invocation": format_invocation(
            "app.ml.train_baseline",
            ["--dataset-export-command", export],
            documented=DOCUMENTED_COMMAND,
        ),
        "sidecar-command": command_from_metadata({"command": export}) or "",
        "sidecar-dataset-export-command": command_from_metadata(
            {"dataset_export_command": export}
        )
        or "",
        "sidecar-export-command": command_from_metadata({"export_command": export}) or "",
        "stored": _stored_export_command(export) or "",
    }
    secrets = (
        ("--password", FLAG_PASSWORD),
        ("--db-password", DB_PASSWORD),
        ("PGPASSWORD", ENV_PASSWORD),
        ("url", URL_PASSWORD),
    )
    assert _leaked(
        [
            (f"{kind}:{name}", secret, output)
            for kind, output in outputs.items()
            for name, secret in secrets
        ]
    ) == []


def test_leak_metrics_json_from_an_export_command_string(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The written metrics file is the sink. A secret there is the bug."""
    out = tmp_path / "metrics.json"
    export = (
        f"PGPASSWORD={ENV_PASSWORD} python -m app.ml.build_dataset "
        f"--password {FLAG_PASSWORD} --db-password {DB_PASSWORD} "
        f"--dsn {_url(URL_PASSWORD)} --out rows.parquet"
    )
    assert (
        train_main(
            [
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
        )
        == 0
    )
    captured = capsys.readouterr()
    metrics = json.loads(out.read_text(encoding="utf-8"))
    fields = {
        "file": out.read_text(encoding="utf-8") + captured.out + captured.err,
        "command": str(metrics["command"]),
        "dataset_export_command": str(metrics["dataset_export_command"]),
    }
    secrets = (
        ("url", URL_PASSWORD),
        ("--password", FLAG_PASSWORD),
        ("--db-password", DB_PASSWORD),
        ("PGPASSWORD", ENV_PASSWORD),
    )
    assert _leaked(
        [
            (f"{field}:{name}", secret, text)
            for field, text in fields.items()
            for name, secret in secrets
        ]
    ) == []


def test_leak_env_values_that_are_not_a_url() -> None:
    """Env names stay. A non-URL value after ``PGPASSWORD=`` or ``MY_PASSWORD=`` must go."""
    cases = {
        "PGPASSWORD": f"PGPASSWORD={ENV_PASSWORD}",
        "MY_PASSWORD": f"MY_PASSWORD={ENV_PASSWORD}",
        "export-PGPASSWORD": f"export PGPASSWORD={ENV_PASSWORD}",
        "spaced-password": f"password = {ENV_PASSWORD}",
    }
    assert _leaked(
        [
            (name, ENV_PASSWORD, mask_argv([token])[0])
            for name, token in cases.items()
        ]
        + [
            (
                "sidecar-" + name,
                ENV_PASSWORD,
                command_from_metadata({"command": token}) or "",
            )
            for name, token in cases.items()
        ]
    ) == []
    # The names themselves are not secrets.
    assert "PGPASSWORD=" in mask_argv([cases["PGPASSWORD"]])[0]
    assert "MY_PASSWORD=" in mask_argv([cases["MY_PASSWORD"]])[0]


def test_leak_password_flag_spellings_mask_argv_misses() -> None:
    """Flag spellings outside the ``--name`` / ``-password`` suffix list."""
    flags = (
        "--pgpassword",
        "--db_password",
        "--db-pwd",
        "--api_key",
        "--db_url",
        "-W",
    )
    assert _leaked(
        [
            (flag, FLAG_PASSWORD, " ".join(mask_argv([flag, FLAG_PASSWORD])))
            for flag in flags
        ]
        + [
            (
                flag + "-equals",
                FLAG_PASSWORD,
                " ".join(mask_argv([f"{flag}={FLAG_PASSWORD}"])),
            )
            for flag in flags
        ]
    ) == []


def test_leak_schemeless_userinfo() -> None:
    """``user:password@host`` with no scheme is still a DSN password."""
    token = f"ml_user:{URL_PASSWORD}@db.internal:5432/nba"
    outputs = [
        mask_argv([token])[0],
        mask_argv(["--out", f"/tmp/{token}/metrics.json"])[1],
        command_from_metadata({"command": token}) or "",
        format_invocation(
            "app.ml.ablation_injury",
            ["--out", token],
            documented="fallback",
        ),
    ]
    assert _leaked([("schemeless", URL_PASSWORD, output) for output in outputs]) == []


def test_leak_query_keys_other_than_password() -> None:
    """``password=`` is masked. ``pwd=`` and ``pass=`` on the same URL are not."""
    pwd = _query_url(FLAG_PASSWORD, "pwd")
    passed = _query_url(DB_PASSWORD, "pass")
    assert _leaked(
        [
            ("pwd", FLAG_PASSWORD, mask_argv([pwd])[0]),
            ("pass", DB_PASSWORD, mask_argv([passed])[0]),
            ("sidecar-pwd", FLAG_PASSWORD, command_from_metadata({"command": pwd}) or ""),
            ("sidecar-pass", DB_PASSWORD, command_from_metadata({"command": passed}) or ""),
        ]
    ) == []


def test_leak_secret_flag_consumes_the_next_token_only() -> None:
    """``--dsn --password <secret>`` treats ``--password`` as the DSN value.

    The bare secret after that pair is left in the clear.
    """
    masked = " ".join(mask_argv(["--dsn", "--password", FLAG_PASSWORD]))
    db_masked = " ".join(
        mask_argv(["--password", "--db-password", DB_PASSWORD, "--dataset", "rows.json"])
    )
    assert _leaked(
        [
            ("dsn-then-password-flag", FLAG_PASSWORD, masked),
            ("password-then-db-password", DB_PASSWORD, db_masked),
        ]
    ) == []


def test_leak_wrote_line_prints_an_out_path_password() -> None:
    """``wrote <path>`` on stdout is the raw path. A URL password in ``--out`` is printed.

    The JSON ``command`` masks that same path. The success line does not.
    """
    from app.ml.ablation_injury import build_parser as ablation_parser

    out_arg = f"/tmp/sub/{_url(URL_PASSWORD)}/out.json"
    trainer = train_baseline.build_parser().parse_args(
        ["--dataset", "rows.json", "--out", out_arg]
    )
    ablation = ablation_parser().parse_args(
        ["--dataset", "rows.json", "--out", out_arg]
    )
    assert _leaked(
        [
            ("train-stdout", URL_PASSWORD, f"wrote {trainer.out}"),
            ("ablation-stdout", URL_PASSWORD, f"wrote {ablation.out}"),
        ]
    ) == []


def test_leak_code_version_keeps_an_explicit_secret() -> None:
    """``--code-version`` is copied into the JSON with no masking.

    A URL in that slot is masked in the command string and kept in
    ``code_version``. A bare password is kept in both.
    """
    bare_command = format_invocation(
        "app.ml.ablation_injury",
        ["--code-version", FLAG_PASSWORD],
        documented="fallback",
    )
    url_command = format_invocation(
        "app.ml.train_baseline",
        ["--code-version", _url(URL_PASSWORD)],
        documented=DOCUMENTED_COMMAND,
    )
    assert _leaked(
        [
            ("bare-command", FLAG_PASSWORD, bare_command),
            ("bare-field", FLAG_PASSWORD, resolve_code_version(FLAG_PASSWORD)),
            ("url-command", URL_PASSWORD, url_command),
            ("url-field", URL_PASSWORD, resolve_code_version(_url(URL_PASSWORD))),
            (
                "url-field-stripped",
                URL_PASSWORD,
                resolve_code_version(f"  {_url(URL_PASSWORD)}  "),
            ),
        ]
    ) == []


def test_bug_non_utf8_sidecar_is_ignored(tmp_path: Path) -> None:
    """An unreadable sidecar returns None. Training still runs.

    ``read_sidecar_metadata`` documents that contract. A non-UTF-8 file
    raises ``UnicodeDecodeError`` instead, and the CLI exits 1.
    """
    dataset = tmp_path / "rows.json"
    dataset.write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    dataset_sidecar_path(dataset).write_bytes(b"\xff\xfe" + BROKEN.encode("latin-1"))
    assert read_sidecar_metadata(dataset) is None
    out = tmp_path / "metrics.json"
    assert (
        train_main(
            ["--dataset", str(dataset), "--out", str(out), "--code-version", "abc1234"]
        )
        == 0
    )


def test_bug_string_false_is_not_stored_as_true(tmp_path: Path) -> None:
    """A non-boolean ``input_from_database_export`` must not be rewritten to true.

    The string ``\"false\"`` is not a bool, so it is ignored. A recorded
    command then forces the flag to true.
    """
    dataset = tmp_path / "rows.parquet"
    dataset.write_bytes(b"")
    _write_meta(
        dataset,
        json.dumps(
            {
                "command": "python -m app.ml.build_dataset --out rows.parquet",
                "input_from_database_export": "false",
            }
        ),
    )
    _command, with_command = resolve_dataset_provenance(dataset)
    bare = tmp_path / "bare.parquet"
    bare.write_bytes(b"")
    _write_meta(
        bare,
        json.dumps({"input_from_database_export": "false"}),
    )
    without_command = resolve_dataset_provenance(bare)[1]
    stored_as_true = [
        name
        for name, value in (
            ("string-false-plus-command", with_command),
            ("string-false-alone", without_command),
        )
        if value is True
    ]
    assert stored_as_true == []
