"""Second-pass QA for PR 144 at ee6be0f.

These tests do not change production code. A test whose name starts with
``test_leak2_`` is expected to fail on this head: the assertion is the
secure behaviour, and a failure is a finding. A test whose name starts
with ``test_hold_`` is expected to pass; those are the mutation checks.

Sentinels in this file are fake. Nothing here is a live credential.
Run from ``backend/``::

    python3 -m pytest tests/test_pr144_provenance_qa2.py --tb=short -q
"""

from __future__ import annotations

import json
from pathlib import Path

from app.dsn import mask_database_url, redact_secrets
from app.ml.train_baseline import (
    command_from_metadata,
    dataset_sidecar_path,
    format_invocation,
    mask_argv,
    mask_command_string,
    read_sidecar_metadata,
    redacted_output_path,
    resolve_code_version,
    resolve_dataset_provenance,
)

URL_PASSWORD = "qa-url-sentinel"
FLAG_PASSWORD = "qa-flag-sentinel"
DB_PASSWORD = "qa-dbpw-sentinel"
ENV_PASSWORD = "qa-env-sentinel"
TAIL = "qa-tail-sentinel"
DOCUMENTED = "fallback"


def _url(password: str, scheme: str = "postgresql") -> str:
    """A fake DSN whose only secret is ``password``. The host is not a secret."""
    return f"{scheme}://ml_user:{password}@db.internal:5432/nba"


def _query_url(password: str, key: str) -> str:
    """A fake DSN with the secret in the query string."""
    return (
        f"postgresql://ml_user@db.internal:5432/nba?{key}={password}&sslmode=require"
    )


def _leaked(pairs: list[tuple[str, str, str]]) -> list[str]:
    """Return case names whose secret still appears. Names only, not values."""
    return [name for name, secret, output in pairs if secret in output]


def _changed(samples: list[tuple[str, str]]) -> list[str]:
    """Return names of texts ``redact_secrets`` rewrites."""
    return [name for name, text in samples if redact_secrets(text) != text]


def test_hold_first_pass_leak_inputs_stay_masked() -> None:
    """Every unit leak from the first pass stays masked on this head.

    The slow ``train_main`` leak is covered by ``test_pr144_provenance_qa.py``.
    """
    command = (
        f"PGPASSWORD={ENV_PASSWORD} python -m app.ml.build_dataset "
        f"--password {FLAG_PASSWORD} --db-password {DB_PASSWORD} "
        f"--dsn {_url(URL_PASSWORD)} --out rows.parquet"
    )
    flags = (
        "--pgpassword",
        "--db_password",
        "--db-pwd",
        "--api_key",
        "--db_url",
        "-W",
    )
    env_tokens = {
        "PGPASSWORD": f"PGPASSWORD={ENV_PASSWORD}",
        "MY_PASSWORD": f"MY_PASSWORD={ENV_PASSWORD}",
        "export-PGPASSWORD": f"export PGPASSWORD={ENV_PASSWORD}",
        "spaced-password": f"password = {ENV_PASSWORD}",
    }
    schemeless = f"ml_user:{URL_PASSWORD}@db.internal:5432/nba"
    out_arg = f"/tmp/sub/{_url(URL_PASSWORD)}/out.json"
    from app.ml.ablation_injury import build_parser as ablation_parser

    parsed_out = redacted_output_path(out_arg)
    ablation_out = ablation_parser().parse_args(
        ["--dataset", "rows.json", "--out", out_arg]
    ).out
    pairs: list[tuple[str, str, str]] = [
        ("command-string", FLAG_PASSWORD, mask_command_string(command)),
        ("command-string-db", DB_PASSWORD, mask_command_string(command)),
        ("command-string-env", ENV_PASSWORD, mask_command_string(command)),
        ("command-string-url", URL_PASSWORD, mask_command_string(command)),
        ("sidecar-command", FLAG_PASSWORD, command_from_metadata({"command": command}) or ""),
        ("sidecar-dataset", DB_PASSWORD, command_from_metadata({"dataset_export_command": command}) or ""),
        ("sidecar-export", ENV_PASSWORD, command_from_metadata({"export_command": command}) or ""),
    ]
    for name, token in env_tokens.items():
        pairs.append((name, ENV_PASSWORD, mask_argv([token])[0]))
        pairs.append((f"sidecar-{name}", ENV_PASSWORD, command_from_metadata({"command": token}) or ""))
    for flag in flags:
        pairs.append((flag, FLAG_PASSWORD, " ".join(mask_argv([flag, FLAG_PASSWORD]))))
        pairs.append((flag + "-equals", FLAG_PASSWORD, " ".join(mask_argv([f"{flag}={FLAG_PASSWORD}"]))))
    pairs.extend(
        [
            ("schemeless-argv", URL_PASSWORD, mask_argv([schemeless])[0]),
            ("schemeless-out", URL_PASSWORD, mask_argv(["--out", f"/tmp/{schemeless}/metrics.json"])[1]),
            ("schemeless-sidecar", URL_PASSWORD, command_from_metadata({"command": schemeless}) or ""),
            (
                "schemeless-ablation",
                URL_PASSWORD,
                format_invocation("app.ml.ablation_injury", ["--out", schemeless], documented=DOCUMENTED),
            ),
            ("query-pwd", FLAG_PASSWORD, mask_argv([_query_url(FLAG_PASSWORD, "pwd")])[0]),
            ("query-pass", DB_PASSWORD, mask_argv([_query_url(DB_PASSWORD, "pass")])[0]),
            (
                "adjacent-secret",
                FLAG_PASSWORD,
                " ".join(mask_argv(["--dsn", "--password", FLAG_PASSWORD])),
            ),
            (
                "adjacent-db-password",
                DB_PASSWORD,
                " ".join(mask_argv(["--password", "--db-password", DB_PASSWORD])),
            ),
            ("wrote-train", URL_PASSWORD, f"wrote {parsed_out}"),
            ("wrote-ablation", URL_PASSWORD, f"wrote {ablation_out}"),
            ("code-bare-command", FLAG_PASSWORD, format_invocation(
                "app.ml.ablation_injury", ["--code-version", FLAG_PASSWORD], documented=DOCUMENTED,
            )),
            ("code-bare-field", FLAG_PASSWORD, resolve_code_version(FLAG_PASSWORD)),
            ("code-url-command", URL_PASSWORD, format_invocation(
                "app.ml.train_baseline", ["--code-version", _url(URL_PASSWORD)], documented=DOCUMENTED,
            )),
            ("code-url-field", URL_PASSWORD, resolve_code_version(_url(URL_PASSWORD))),
            ("code-url-stripped", URL_PASSWORD, resolve_code_version(f"  {_url(URL_PASSWORD)}  ")),
        ]
    )
    assert _leaked(pairs) == []


def test_hold_separate_token_quoted_password_is_masked() -> None:
    """``--password 'a <secret>'`` as separate tokens is masked, and ``-W`` is too."""
    forms = [
        f"python --password 'a {TAIL}'",
        f'python --password "a {TAIL}"',
        f"--password='{TAIL}'",
        f'--password="{TAIL}"',
        f"psql -W {TAIL}",
        f"psql -W{TAIL}",
        f"psql -W={TAIL}",
    ]
    pairs = [(f"form-{index}", TAIL, mask_command_string(text)) for index, text in enumerate(forms)]
    pairs.append(("argv-W", TAIL, " ".join(mask_argv(["-W", TAIL]))))
    pairs.append(("argv-W-glued", TAIL, " ".join(mask_argv([f"-W{TAIL}"]))))
    assert _leaked(pairs) == []


def test_hold_unbalanced_single_word_does_not_crash() -> None:
    """An unmatched quote falls back without raising and hides a one-word secret."""
    text = f"python --password '{TAIL}"
    masked = mask_command_string(text)
    assert TAIL not in masked
    url = f"python --dsn 'postgresql://ml_user:{URL_PASSWORD}@db.internal:5432/nba"
    assert URL_PASSWORD not in mask_command_string(url)
    env = f"export AWS_SECRET_ACCESS_KEY='{ENV_PASSWORD}"
    assert ENV_PASSWORD not in mask_command_string(env)


def test_hold_env_pairs_and_empty_values() -> None:
    """``AWS_SECRET_ACCESS_KEY`` and ``*_TOKEN`` lose the value. An empty value does not raise."""
    names = (
        "AWS_SECRET_ACCESS_KEY",
        "MY_PASSWORD",
        "MY_PWD",
        "MY_TOKEN",
        "GITHUB_TOKEN",
        "AWS_SESSION_TOKEN",
        "MY_SECRET",
        "API_KEY",
        "PGPASSWORD",
        "TOKEN",
    )
    pairs: list[tuple[str, str, str]] = []
    for name in names:
        token = f"{name}={ENV_PASSWORD}"
        pairs.append((name, ENV_PASSWORD, mask_argv([token])[0]))
        pairs.append((f"export-{name}", ENV_PASSWORD, mask_command_string(f"export {token}")))
        # ``TOKEN`` is the whole name, not a ``_TOKEN`` suffix. Spacing is a
        # separate case. Every other name here is an exact or suffix match.
        if name != "TOKEN":
            pairs.append(
                (f"spaced-{name}", ENV_PASSWORD, mask_argv([f"{name} = {ENV_PASSWORD}"])[0])
            )
    pairs.append(("database-url", URL_PASSWORD, mask_argv([f"DATABASE_URL={_url(URL_PASSWORD)}"])[0]))
    assert _leaked(pairs) == []
    for name in ("AWS_SECRET_ACCESS_KEY", "MY_TOKEN", "PGPASSWORD"):
        assert mask_argv([f"{name}="])[0] == f"{name}="


def test_hold_code_version_rule_keeps_safe_values_and_redacts_urls() -> None:
    """A free-form label is unknown. A label that contains a URL password is redacted."""
    assert resolve_code_version("not-a-sha") == "unknown"
    assert resolve_code_version("release notes") == "unknown"
    assert resolve_code_version("main/feature") == "unknown"
    full_sha = "a" * 40
    assert resolve_code_version(full_sha) == full_sha
    long_token = "pw12345678901"
    assert resolve_code_version(long_token) == "unknown"
    label = f"main/user:{URL_PASSWORD}@db.internal"
    field = resolve_code_version(label)
    assert URL_PASSWORD not in field
    assert "db.internal" in field
    command = format_invocation(
        "app.ml.train_baseline",
        ["--code-version", label],
        documented=DOCUMENTED,
    )
    assert URL_PASSWORD not in command
    assert "db.internal" in command
    spaced = f"release user:{URL_PASSWORD}@db.internal"
    spaced_field = resolve_code_version(spaced)
    assert URL_PASSWORD not in spaced_field
    assert "db.internal" in spaced_field


def test_hold_benign_text_the_old_redactor_kept() -> None:
    """Host, player, email, and ISO text that the previous redactor left alone stays intact."""
    samples = [
        "host:5432",
        "player@team",
        "user@example.com",
        "2026-03-16T12:30:00Z",
        "2026-03-16T12:30:00+00:00",
        "score 12:30",
        "compass=north",
        "bypass=1",
        "file:line",
        "postgresql://novig@localhost:5432/novig_nba",
        "redis://localhost:6379",
    ]
    assert _changed([(text, text) for text in samples]) == []
    url = "postgresql://novig:novig@localhost:5432/novig_nba"
    assert mask_database_url(url) == "postgresql://novig:***@localhost:5432/novig_nba"
    plain = "postgresql://novig@localhost:5432/novig_nba"
    assert mask_database_url(plain) == plain


def test_hold_false_zero_and_no(tmp_path: Path) -> None:
    """The strings ``false``, ``0``, and ``no`` are false even when a command is stored."""
    dataset = tmp_path / "rows.parquet"
    dataset.write_bytes(b"")
    for word, expected in (
        ("false", False),
        ("False", False),
        ("0", False),
        ("no", False),
        ("true", True),
        ("1", True),
        ("yes", True),
    ):
        dataset_sidecar_path(dataset).write_text(
            json.dumps(
                {
                    "command": "python -m app.ml.build_dataset --out rows.parquet",
                    "input_from_database_export": word,
                }
            ),
            encoding="utf-8",
        )
        assert resolve_dataset_provenance(dataset)[1] is expected
    dataset_sidecar_path(dataset).write_text(
        json.dumps({"input_from_database_export": 0, "command": "python -m x"}),
        encoding="utf-8",
    )
    # A JSON number is not the string ``0``. It must not be rewritten to true.
    assert resolve_dataset_provenance(dataset)[1] is not True


def test_hold_non_utf8_sidecar_returns_none(tmp_path: Path) -> None:
    """``UnicodeDecodeError`` is ignored. The reader returns None and does not raise."""
    dataset = tmp_path / "rows.json"
    dataset.write_text("[]", encoding="utf-8")
    dataset_sidecar_path(dataset).write_bytes(b"\xff\xfe")
    assert read_sidecar_metadata(dataset) is None


def test_leak2_quoted_equals_password_keeps_the_tail() -> None:
    """``--password='a b'`` must not leave the second word in the recorded command."""
    forms = [
        f"--password='a {TAIL}'",
        f'--password="a {TAIL}"',
        f"\"--password='a {TAIL}'\"",
        f"--password='a b {TAIL}'",
    ]
    assert _leaked(
        [(f"quoted-{index}", TAIL, mask_command_string(text)) for index, text in enumerate(forms)]
    ) == []


def test_leak2_unbalanced_quote_keeps_the_tail() -> None:
    """A fallback split of an unmatched quote must hide every word of the secret."""
    text = f"python --password 'alpha {TAIL}"
    try:
        masked = mask_command_string(text)
    except ValueError:
        masked = "CRASHED"
    assert TAIL not in masked


def test_leak2_code_version_rule_stores_a_secret() -> None:
    """A tag, a short hex token, or a space/slash label must not store a bare secret."""
    cases = {
        "hunter2": "hunter2",
        "pw123": "pw123",
        "tag12": "pw1234567890",
        "hex4": "ab12",
        "main/pw123": "pw123",
        "release hunter2": "hunter2",
    }
    pairs: list[tuple[str, str, str]] = []
    for label, secret in cases.items():
        value = label if label in {"main/pw123", "release hunter2"} else secret
        pairs.append((f"field-{label}", secret, resolve_code_version(value)))
        command = format_invocation(
            "app.ml.train_baseline",
            ["--code-version", value],
            documented=DOCUMENTED,
        )
        pairs.append((f"command-{label}", secret, command))
    assert _leaked(pairs) == []


def test_leak2_env_names_outside_the_suffix_list() -> None:
    """``SECRET=``, ``APIKEY=``, and ``AWS_ACCESS_KEY_ID=`` are still recorded."""
    tokens = {
        "SECRET": f"SECRET={ENV_PASSWORD}",
        "APIKEY": f"APIKEY={ENV_PASSWORD}",
        "AWS_ACCESS_KEY_ID": f"AWS_ACCESS_KEY_ID={ENV_PASSWORD}",
        "spaced-TOKEN": f"TOKEN = {ENV_PASSWORD}",
    }
    assert _leaked(
        [(name, ENV_PASSWORD, mask_command_string(token)) for name, token in tokens.items()]
    ) == []


def test_leak2_redact_mangles_counters_clocks_and_mailto() -> None:
    """``pass=3``, ``12:30@``, and ``mailto:`` are not passwords and must stay as written.

    ``Alice:bob@example.com`` is masked. It has the same shape as a letter
    password on a dotted host. A plain ``alice@example.com`` has no colon
    and is not in this list.
    """
    samples = [
        ("pass=3", "pass=3"),
        ("pwd=3", "pwd=3"),
        ("token=3", "token=3"),
        ("api_key=3", "api_key=3"),
        ("api-key=3", "api-key=3"),
        ("PASS=3", "PASS=3"),
        ("completed-pass", "completed pass=3 of 10"),
        ("clock-at", "time 12:30@venue"),
        ("clock-bare", "12:30@venue"),
        ("iso-at", "T12:30:00@UTC"),
        ("player-jersey", "player:23@team"),
        ("mailto", "mailto:user@example.com"),
        ("query-pass", "postgresql://user@host/db?pass=3&sslmode=require"),
    ]
    assert _changed(samples) == []
    colon_email = redact_secrets("Alice:bob@example.com")
    assert colon_email == "Alice:***@example.com"
    assert "bob" not in colon_email
    clock_path = "/tmp/12:30@venue/out.json"
    counter_path = "/tmp/pass=3/out.json"
    assert str(redacted_output_path(clock_path)) == clock_path
    assert str(redacted_output_path(counter_path)) == counter_path


def test_leak2_spaced_pass_counter_is_masked_as_an_env_name() -> None:
    """``pass = 3`` is a counter. The env-name rule must not blank it."""
    assert mask_argv(["pass = 3"])[0] == "pass = 3"
    assert "3" in mask_command_string("echo pass = 3")


def test_leak2_adjacent_ordinary_flag_leaves_the_secret() -> None:
    """``--password --dataset <secret>`` must not record the secret."""
    masked = " ".join(mask_argv(["--password", "--dataset", FLAG_PASSWORD]))
    assert FLAG_PASSWORD not in masked
    out_masked = " ".join(mask_argv(["--dsn", "--out", DB_PASSWORD]))
    assert DB_PASSWORD not in out_masked
