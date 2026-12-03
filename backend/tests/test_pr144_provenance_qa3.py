"""Third-pass QA for PR 144 at f2b902d.

These tests do not change production code. A test whose name starts with
``test_leak3_`` is expected to fail on this head: the assertion is the
secure behaviour, and a failure is a finding. A test whose name starts
with ``test_hold_`` is expected to pass; those are the mutation checks.

Sentinels in this file are fake. Nothing here is a live credential.
Run from ``backend/``::

    python3 -m pytest tests/test_pr144_provenance_qa3.py --tb=short -q
"""

from __future__ import annotations

import os
from pathlib import Path

from app.ml.ablation_injury import build_parser as ablation_parser
from app.ml.train_baseline import (
    build_parser,
    format_invocation,
    mask_argv,
    mask_command_string,
    output_path,
    resolve_code_version,
    write_metrics,
)

SECRET = "qa-tail-sentinel"
ENV = "qa-env-sentinel"
URL_PASSWORD = "qa-url-sentinel"
DOCUMENTED = "fallback"


def _leaked(pairs: list[tuple[str, str, str]]) -> list[str]:
    """Return case names whose secret still appears. Names only, not values."""
    return [name for name, secret, output in pairs if secret in output]


def _url(password: str) -> str:
    """A fake DSN whose only secret is ``password``."""
    return f"postgresql://ml_user:{password}@db.internal:5432/nba"


def test_hold_out_path_writes_the_given_path(tmp_path: Path) -> None:
    """``--out`` opens the path the caller passed. Masking is only ``str()``.

    ``pass=``, ``token=``, and ``user:pw@`` are not scheme URLs, so both the
    opened path and ``str()`` keep them. A scheme URL is opened with its
    password still in the path; ``str()`` drops that password.
    """
    nested = (
        tmp_path
        / "pass=3"
        / "token=abc"
        / f"ml_user:{URL_PASSWORD}@db.internal"
        / "out.json"
    )
    raw = str(nested)
    args = build_parser().parse_args(["--dataset", "rows.json", "--out", raw])
    ablation = ablation_parser().parse_args(["--dataset", "rows.json", "--out", raw])
    assert type(args.out).__name__ == "_OutputPath"
    assert os.fspath(args.out) == raw
    assert os.fspath(ablation.out) == raw
    assert str(args.out) == raw
    write_metrics({"ok": True}, args.out)
    assert nested.is_file()
    assert '"ok": true' in nested.read_text(encoding="utf-8")

    scheme = tmp_path.as_posix() + "/wrap/" + _url(URL_PASSWORD) + "/m.json"
    parsed = output_path(scheme)
    assert URL_PASSWORD not in str(parsed)
    assert "db.internal" in str(parsed)
    assert "***" in str(parsed)
    write_metrics({"ok": True}, parsed)
    opened = os.fspath(parsed)
    assert URL_PASSWORD in opened
    assert os.path.isfile(opened)
    assert "***" not in opened


def test_hold_split_then_mask_and_unbalanced_quote() -> None:
    """Quotes are split before masking. An unmatched quote becomes ``***``."""
    forms = [
        f"--password='a {SECRET}'",
        f'--password "a b {SECRET}"',
        f"--password=a\\ {SECRET}",
        f"python --password --dataset {SECRET}",
    ]
    assert _leaked(
        [(f"form-{index}", SECRET, mask_command_string(text)) for index, text in enumerate(forms)]
    ) == []
    assert mask_command_string('--password "a b c"') == "--password ***"
    unbalanced = f"python --password 'alpha {SECRET}"
    assert mask_command_string(unbalanced) == "***"
    assert SECRET not in mask_command_string(unbalanced)


def test_hold_substring_env_and_adjacent_flag() -> None:
    """A marker inside the env name is masked. The token after a bare flag is hidden."""
    names = ("MY_DB_PASSWORD", "X_API_TOKEN_2", "AWS_ACCESS_KEY_ID", "SECRET", "APIKEY")
    pairs = [
        (name, ENV, mask_argv([f"{name}={ENV}"])[0])
        for name in names
    ]
    assert _leaked(pairs) == []
    for name in names:
        assert name in mask_argv([f"{name}={ENV}"])[0]
    masked = mask_argv(["--password", "--dataset", SECRET])
    assert SECRET not in masked
    assert "--dataset" in masked
    assert "--password" in masked


def test_hold_code_version_redacts_urls_and_rejects_digits() -> None:
    """Hex 7–40 and a ``v1.2.3`` tag are kept. A URL is not stored raw."""
    assert resolve_code_version("abc1234") == "abc1234"
    assert resolve_code_version("a" * 40) == "a" * 40
    assert resolve_code_version("not-a-sha") == "unknown"
    assert resolve_code_version("v1.2.3") == "v1.2.3"
    assert resolve_code_version("v1.2.3-4-gabcdef1") == "v1.2.3-4-gabcdef1"
    for value in (
        "hunter2",
        "pw123",
        "ab12",
        "abc123",
        "main/pw123",
        "release hunter2",
        "correcthorsebatterystaple",
        "a" * 41,
    ):
        assert resolve_code_version(value) == "unknown"
        command = format_invocation(
            "app.ml.train_baseline",
            ["--code-version", value],
            documented=DOCUMENTED,
        )
        assert value not in command
    field = resolve_code_version(_url(URL_PASSWORD))
    assert URL_PASSWORD not in field
    assert "db.internal" in field
    assert resolve_code_version("token=abc") == "token=***"
    assert resolve_code_version("pass=xyz") == "pass=***"
    command = format_invocation(
        "app.ml.train_baseline",
        ["--code-version", _url(URL_PASSWORD)],
        documented=DOCUMENTED,
    )
    assert URL_PASSWORD not in command
    assert "db.internal" in command


def test_leak3_digit_free_code_version_stores_a_secret() -> None:
    """A digit-free password must not be stored as a code version."""
    cases = {
        "letmein": "letmein",
        "hunter": "hunter",
        "swordfish": "swordfish",
        "main/letmein": "letmein",
        "release letmein": "letmein",
        "correct horse battery staple": "horse",
    }
    pairs: list[tuple[str, str, str]] = []
    for value, secret in cases.items():
        pairs.append((f"field-{value}", secret, resolve_code_version(value)))
        command = format_invocation(
            "app.ml.train_baseline",
            ["--code-version", value],
            documented=DOCUMENTED,
        )
        pairs.append((f"command-{value}", secret, command))
    assert _leaked(pairs) == []


def test_leak3_key_substring_blanks_ordinary_env_names() -> None:
    """``KEY`` inside ``DONKEY`` or ``HOCKEY`` is not a secret name."""
    samples = {
        "DONKEY": "DONKEY=3",
        "HOCKEY": "HOCKEY=3",
        "PRIMARY_KEY": "PRIMARY_KEY=player_id",
        "MY_TOKENIZER": "MY_TOKENIZER=3",
        "PASSWORDLESS": "PASSWORDLESS=3",
    }
    changed = [name for name, text in samples.items() if mask_argv([text])[0] != text]
    assert changed == []


def test_leak3_wrote_line_prints_a_schemeless_password(tmp_path: Path) -> None:
    """The printed ``wrote`` line must not keep ``user:password@host``."""
    raw = str(tmp_path / f"ml_user:{URL_PASSWORD}@db.internal" / "out.json")
    args = build_parser().parse_args(["--dataset", "rows.json", "--out", raw])
    assert URL_PASSWORD not in f"wrote {args.out}"
