"""Fourth-pass QA for PR 144.

``test_leak4_`` is the regression for a scheme-less password in error text.
It must pass. ``test_hold_`` locks the rules that stay.

Sentinels in this file are fake. Nothing here is a live credential.
Run from ``backend/``::

    python3 -m pytest tests/test_pr144_provenance_qa4.py --tb=short -q
"""

from __future__ import annotations

import os
from pathlib import Path

from app.dsn import redact_secrets
from app.ml.ablation_injury import build_parser as ablation_parser
from app.ml.train_baseline import (
    build_parser,
    format_invocation,
    mask_argv,
    mask_command_string,
    resolve_code_version,
    write_metrics,
)

ENV = "qa-env-sentinel"
URL_PASSWORD = "qa-url-sentinel"
DOCUMENTED = "fallback"


def _leaked(pairs: list[tuple[str, str, str]]) -> list[str]:
    """Return case names whose secret still appears. Names only."""
    return [name for name, secret, output in pairs if secret in output]


def _command(value: str) -> str:
    """Recorded command for one ``--code-version`` value."""
    return format_invocation(
        "app.ml.train_baseline",
        ["--code-version", value],
        documented=DOCUMENTED,
    )


def test_hold_code_version_accepts_only_sha_or_describe_tag() -> None:
    """Hex 7–40 and ``v1.2.3[-N-gHEX]`` are kept. Everything else is unknown."""
    kept = (
        "abc1234",
        "ABCDEF1",
        "deadbeef",
        "a" * 40,
        "v1.2.3",
        "v1.2.3-4-gabcdef1",
        "v1.2.3-4-gABCDEF1",
    )
    for value in kept:
        assert resolve_code_version(value) == value
        assert value in _command(value)
    rejected = (
        "letmein",
        "swordfish",
        "main/letmein",
        "correct horse battery staple",
        "v1.2",
        "v1.2.3-4-gXYZ",
        "v1.2.3-4-gabc123",
        "abc123",
        "a" * 41,
        "deadbeefZ",
        "not-a-sha",
        "library",
        "kept",
        "V1.2.3",
        "v1.2.3-letmein",
        "abc1234letmein",
        "v1.2.3\nletmein",
    )
    pairs: list[tuple[str, str, str]] = []
    for value in rejected:
        assert resolve_code_version(value) == "unknown", value
        pairs.append((value, value, _command(value)))
    assert _leaked(pairs) == []
    # A trailing newline is stripped before the check, on the field and on
    # the command. Both keep the tag and neither keeps the newline.
    assert resolve_code_version("v1.2.3\n") == "v1.2.3"
    assert "\n" not in resolve_code_version("v1.2.3\n")
    command = _command("v1.2.3\n")
    assert "v1.2.3" in command
    assert "\n" not in command


def test_hold_code_version_redacts_url_and_key_value() -> None:
    """A URL keeps the host. ``token=`` and ``pass=`` keep the key. The secret is absent."""
    url = f"postgresql://ml_user:{URL_PASSWORD}@db.internal:5432/nba"
    field = resolve_code_version(url)
    command = _command(url)
    assert URL_PASSWORD not in field
    assert URL_PASSWORD not in command
    assert "db.internal" in field
    assert "db.internal" in command
    assert resolve_code_version("token=abc") == "token=***"
    assert resolve_code_version("pass=xyz") == "pass=***"
    assert "abc" not in _command("token=abc")
    assert "xyz" not in _command("pass=xyz")


def test_hold_env_parts_and_ordinary_names() -> None:
    """Secret markers match whole ``_`` parts. Ordinary names stay."""
    masked = (
        "PASSWORD",
        "SECRET",
        "TOKEN",
        "PWD",
        "APIKEY",
        "PGPASSWORD",
        "ACCESS_KEY_ID",
        "API_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "DB_PASSWORD",
        "GITHUB_TOKEN",
        "github_token",
        "x_password_file",
        "X_PASSWORD_FILE",
        "my_db_password",
    )
    kept = (
        "DONKEY",
        "HOCKEY",
        "PRIMARY_KEY",
        "MY_TOKENIZER",
        "PASSWORDLESS",
    )
    assert _leaked([(name, ENV, mask_argv([f"{name}={ENV}"])[0]) for name in masked]) == []
    for name in kept:
        assert mask_argv([f"{name}=3"])[0] == f"{name}=3"
    assert mask_argv(["pass = 3"])[0] == "pass = 3"


def test_hold_wrote_format_hides_schemeless_and_str_stays_the_path(tmp_path: Path) -> None:
    """``f"{path}"`` redacts. ``str(path)`` and the opened file stay on the given path."""
    raw = str(tmp_path / f"ml_user:{URL_PASSWORD}@db.internal" / "out.json")
    trainer = build_parser().parse_args(["--dataset", "rows.json", "--out", raw])
    ablation = ablation_parser().parse_args(["--dataset", "rows.json", "--out", raw])
    assert os.fspath(trainer.out) == raw
    assert os.fspath(ablation.out) == raw
    assert str(trainer.out) == raw
    assert str(ablation.out) == raw
    assert URL_PASSWORD not in f"wrote {trainer.out}"
    assert URL_PASSWORD not in f"wrote {ablation.out}"
    write_metrics({"ok": True}, trainer.out)
    assert Path(raw).is_file()
    quoted = mask_command_string("--password='a qa-tail-sentinel'")
    assert "qa-tail-sentinel" not in quoted
    assert mask_command_string("python --password 'alpha qa-tail-sentinel") == "***"


def test_leak4_error_text_prints_a_schemeless_password(tmp_path: Path) -> None:
    """A failed ``--out`` must not print ``user:password@host`` on stderr."""
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    raw = str(blocked / f"ml_user:{URL_PASSWORD}@db.internal" / "out.json")
    parsed = build_parser().parse_args(["--dataset", "rows.json", "--out", raw])
    try:
        parsed.out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        printed = redact_secrets(str(exc))
    else:
        printed = ""
    assert URL_PASSWORD not in printed
