"""Train the pregame baseline and write aggregate metrics.

One row is one player-game from the dataset export. The model predicts the
stat (``y_<market>``). It does not read prop lines as features. Lines, when
a JSON file is passed, are used only to grade a row, and only when
``snapshot_at <=`` that row's T.

Run from ``backend/``::

    DATABASE_URL="" python -m app.ml.train_baseline \\
        --dataset tests/fixtures/spo158/synthetic_player_games.json \\
        --lines tests/fixtures/spo158/synthetic_prop_lines.json \\
        --out ../docs/decisions/SPO-158/baseline_metrics_synthetic.json

A Parquet file from ``python -m app.ml.build_dataset`` is the same kind of
input. This command does not open a database, does not write the
``predictions`` table, and does not import the API.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor

from app.dsn import redact_secrets
from app.ml.baseline import (
    BINARY_MARKETS,
    SEED,
    SPLIT_SIDE,
    SPLIT_VALIDATION,
    SUM_MARKETS,
    T_RULE_TEXT,
    BaselineError,
    DatasetSplit,
    PropLine,
    assert_seasons_for_fit,
    excluded_feature_names,
    feature_matrix,
    headline_feature_names,
    index_prop_lines,
    label_column,
    line_values_for_frame,
    naive_column,
    parse_prop_line,
    positive_rate,
    score_probability,
    score_regression,
    split_dataset,
)

logger = logging.getLogger(__name__)

DOCUMENTED_COMMAND = (
    "DATABASE_URL=\"\" python -m app.ml.train_baseline "
    "--dataset tests/fixtures/spo158/synthetic_player_games.json "
    "--lines tests/fixtures/spo158/synthetic_prop_lines.json "
    "--out ../docs/decisions/SPO-158/baseline_metrics_synthetic.json"
)

# parents: ml -> app -> backend -> repo root. Git runs here so a caller
# whose working directory is ``backend/`` still finds the repository.
_REPO_ROOT = Path(__file__).resolve().parents[3]

# Secret-flag names after ``_`` is rewritten to ``-`` and the name is
# lowercased. Underscore spellings are not listed here: ``--db_password``
# matches only because of that rewrite. ``-W`` is the short form of a
# password prompt (libpq).
_SECRET_FLAG_EXACT = {
    "--password",
    "--db-password",
    "--pgpassword",
    "--db-pwd",
    "--pwd",
    "--pass",
    "--api-key",
    "--token",
    "--secret",
    "--dsn",
    "--db-url",
    "--database-url",
    "--passwd",
    "--apikey",
    "--database-password",
    "-w",
}
# Matched against the flag stem after the same normalisation. ``password``
# is a substring so ``--pgpassword`` and ``--db-password`` both match.
_SECRET_STEM_MARKERS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "api-key",
    "dsn",
    "db-url",
    "database-url",
)
# Sidecar keys that hold the build_dataset invocation. ``build_dataset``
# does not write them today. The reader still looks, so a later export
# that adds one is picked up without a trainer change.
_EXPORT_COMMAND_KEYS = ("dataset_export_command", "command", "export_command")
_EXPORT_COMMAND_FLAGS = {"--dataset-export-command"}
_CODE_VERSION_FLAGS = {"--code-version"}
# Explicit ``--code-version`` values that are stored as written. Anything
# else, after URL redaction, is ``unknown``. ``not-a-sha`` and ``letmein``
# are not versions. ``v1.2.3`` and ``v1.2.3-4-g<sha>`` are.
_HEX_SHA = re.compile(r"[0-9a-fA-F]{7,40}")
_DESCRIBE_VERSION = re.compile(
    r"v\d+\.\d+\.\d+(?:-\d+-g[0-9a-fA-F]{7,40})?"
)
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ENV_ASSIGNMENT = re.compile(
    r"(?i)(?P<prefix>(?:^|\s)(?:export\s+)?)(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?P<eq>\s*=\s*)(?P<value>[^\s&;#]+)"
)
# Whole ``_``-separated parts. ``MY_TOKENIZER`` does not contain the part
# ``TOKEN``. ``PASSWORDLESS`` is not ``PASSWORD``. ``KEY`` is not a part:
# ``PRIMARY_KEY`` is not a secret. ``ACCESS_KEY_ID`` and ``API_KEY`` are
# compounds below. ``pass`` is not here, so ``pass = 3`` stays a counter.
_SECRET_NAME_PARTS = frozenset(
    {"PASSWORD", "SECRET", "TOKEN", "PWD", "APIKEY", "PGPASSWORD"}
)
_SECRET_NAME_COMPOUNDS = (
    ("ACCESS", "KEY", "ID"),
    ("API", "KEY"),
)
# Recorded commands only. ``dsn.redact_secrets`` does not use this pattern.
_PROVENANCE_KEYWORD = re.compile(
    r"(?i)(\b(?:password|passwd|pwd|pass|token|api_key|api-key)=)([^&\s#]+)"
)
# ``user:password@host`` with no scheme. The user must start with a letter,
# so ``12:30@venue`` does not match.
_SCHEMELESS_USERINFO = re.compile(
    r"(?P<user>[A-Za-z_][A-Za-z0-9_.%-]*):(?P<password>[^@\s/:]+)@"
)
_FALSE_EXPORT_WORDS = {"false", "0", "no"}
_TRUE_EXPORT_WORDS = {"true", "1", "yes"}


def _normalise_flag(name: str) -> str:
    """Lowercase a flag and treat ``_`` as ``-``."""
    return name.lower().replace("_", "-")


def _flag_name(token: str) -> str:
    """Return the flag in ``--name``, ``--name=value``, or ``-W=value``."""
    if token.startswith("-") and "=" in token:
        return token.split("=", 1)[0]
    return token


def _is_secret_flag(name: str) -> bool:
    """True when ``name`` carries a DSN or a password.

    ``_`` is rewritten to ``-`` before the comparison, so ``--db_password``
    and ``--api_key`` are secret flags. ``-W`` is a secret flag. The value
    after it, and ``-Wvalue``, are masked.
    """
    normalised = _normalise_flag(name)
    if normalised in _SECRET_FLAG_EXACT:
        return True
    stem = normalised.lstrip("-")
    return any(marker in stem for marker in _SECRET_STEM_MARKERS)


def _attached_short_w(token: str) -> bool:
    """True for ``-Wvalue`` (the value is glued to ``-W``)."""
    return (
        len(token) > 2
        and token.startswith("-")
        and not token.startswith("--")
        and token[1] in "Ww"
        and "=" not in token
    )


def _equals_parts(token: str) -> tuple[str, str] | None:
    """Split ``--flag=value`` or ``-W=value``. A token without ``=`` returns None."""
    if token.startswith("-") and "=" in token:
        flag, value = token.split("=", 1)
        if len(flag) > 1:
            return flag, value
    return None


def _starts_secret_flag(token: str) -> bool:
    """True when ``token`` is itself a secret flag, not a secret value.

    An env assignment such as ``PGPASSWORD=value`` contains the word
    ``password`` but it is not a flag. Only tokens that start with ``-``
    are flags.
    """
    if not token.startswith("-"):
        return False
    if _attached_short_w(token):
        return True
    return _is_secret_flag(_flag_name(token))


def _env_name_is_fully_secret(name: str) -> bool:
    """True when the whole ``NAME=value`` value is a password or a key.

    Parts are split on ``_`` and compared whole. ``MY_TOKEN`` matches.
    ``MY_TOKENIZER``, ``DONKEY``, ``HOCKEY``, ``PRIMARY_KEY``, and
    ``PASSWORDLESS`` do not. ``AWS_ACCESS_KEY_ID`` and ``API_KEY`` match
    as compounds. ``PGPASSWORD`` is one part.
    """
    parts = tuple(part for part in name.upper().split("_") if part)
    if any(part in _SECRET_NAME_PARTS for part in parts):
        return True
    for compound in _SECRET_NAME_COMPOUNDS:
        width = len(compound)
        for start in range(0, len(parts) - width + 1):
            if parts[start : start + width] == compound:
                return True
    return False


def _env_name_is_url(name: str) -> bool:
    """True when ``NAME`` holds a URL and only the userinfo should be masked."""
    upper = name.upper()
    return upper == "DATABASE_URL" or upper.endswith(("_URL", "_DSN"))


def _mask_schemeless_userinfo(match: re.Match[str]) -> str:
    """Replace a scheme-less DSN password.

    A digit-only password is a clock or a jersey (``12:30@``, ``player:23@``).
    A letter-only password in front of a dotted host with no port and no
    path is an address (``Alice:bob@example.com``, ``mailto:user@host``).
    """
    password = match.group("password")
    if password.isdigit():
        return match.group(0)
    rest = match.string[match.end() :]
    host_match = re.match(r"[A-Za-z0-9.-]+", rest)
    host = host_match.group(0) if host_match else ""
    tail = rest[len(host) :]
    has_port_or_path = tail.startswith((":", "/"))
    if password.isalpha() and "." in host and not has_port_or_path:
        return match.group(0)
    return f"{match.group('user')}:***@"


def _redact_provenance(text: str) -> str:
    """Mask passwords in text that is written into provenance.

    ``redact_secrets`` masks a scheme URL and ``password=`` only. Shared
    log lines keep using that. A recorded command also masks
    ``user:password@host`` and ``pwd=``, ``pass=``, ``passwd=``, ``token=``,
    ``api_key=``, and ``api-key=``.
    """
    masked = redact_secrets(text)
    masked = _SCHEMELESS_USERINFO.sub(_mask_schemeless_userinfo, masked)
    return _PROVENANCE_KEYWORD.sub(r"\1***", masked)


def _mask_assigned_value(name: str, value: str) -> str:
    """Mask one ``NAME=value`` value. An empty value stays empty."""
    if not value:
        return value
    if _env_name_is_fully_secret(name):
        return "***"
    if _env_name_is_url(name):
        return _redact_provenance(value)
    return value


def _mask_env_assignments(text: str) -> str:
    """Mask ``NAME=value`` and ``name = value`` inside one token.

    A name whose ``_``-separated parts are ``PASSWORD``, ``SECRET``,
    ``TOKEN``, ``PWD``, ``APIKEY``, or ``PGPASSWORD`` loses the whole
    value, as do ``ACCESS_KEY_ID`` and ``API_KEY``. ``DATABASE_URL`` and
    names ending in ``_URL`` or ``_DSN`` keep the name and the host.
    ``NAME=`` with an empty value is unchanged, because the value pattern
    requires one character.
    """

    def replace(match: re.Match[str]) -> str:
        name = match.group("name")
        masked_value = _mask_assigned_value(name, match.group("value"))
        if masked_value == match.group("value") and not _env_name_is_fully_secret(name):
            if not _env_name_is_url(name):
                return match.group(0)
        return f"{match.group('prefix')}{name}{match.group('eq')}{masked_value}"

    return _ENV_ASSIGNMENT.sub(replace, text)


def _mask_plain_token(token: str) -> str:
    """Mask a token that is not a secret flag.

    Env assignments are masked first, then any URL or ``pwd=`` form still
    in the token. The second step is provenance-only.
    """
    return _redact_provenance(_mask_env_assignments(token))


def _is_accepted_code_version(value: str) -> bool:
    """True for hex 7–40 or ``v<major>.<minor>.<patch>[-<n>-g<sha>]``."""
    return (
        _HEX_SHA.fullmatch(value) is not None
        or _DESCRIBE_VERSION.fullmatch(value) is not None
    )


def _stored_code_version(value: str) -> str:
    """Return the ``code_version`` field for one explicit value.

    A URL or ``key=value`` password is redacted first and that text is
    stored, so the host or the key name stays. Otherwise only hex of
    length 7–40, or ``v1.2.3`` with an optional ``-<n>-g<sha>``, is kept.
    ``letmein``, ``not-a-sha``, ``library``, and ``kept`` are ``unknown``.
    """
    redacted = _redact_provenance(value)
    if redacted != value:
        return redacted
    if _is_accepted_code_version(value):
        return value
    return "unknown"


def _mask_code_version_token(value: str) -> str:
    """Redact one ``--code-version`` argument for the recorded command.

    The field stores ``unknown`` for a rejected value. The command stores
    ``***`` so the rejected text is not in the command either. A redacted
    URL is stored in both, because the host is not the secret.
    """
    stored = _stored_code_version(value)
    if stored == "unknown":
        return "***"
    return stored


def _mask_secret_slot(value: str, *, preserve_structured_secrets: bool) -> str:
    """Hide a secret-flag value.

    Argv slots are replaced with ``***``. A command string keeps a URL's
    host: the password is removed and the rest of the URL stays, because
    the string is a record of the export, not only a secret slot.
    """
    if not preserve_structured_secrets:
        return "***"
    redacted = _mask_plain_token(value)
    if redacted != value or "***" in value:
        return redacted
    return "***"


def _is_option_token(token: str) -> bool:
    """True when ``token`` is a flag, so it is not the secret's value.

    ``--password --dataset <secret>`` must hide ``<secret>``. ``--dataset``
    is a flag and is not that value. ``-`` and ``--`` are not flags.
    """
    return token.startswith("-") and token not in {"-", "--"}


def mask_argv(
    argv: Sequence[str],
    *,
    split_commands: bool = True,
    preserve_structured_secrets: bool = False,
) -> list[str]:
    """Mask DSN passwords and password-like values in CLI arguments.

    A value after a secret flag becomes ``***``, including ``--flag=value``,
    ``-W value``, and ``-Wvalue``. Flags between the secret flag and its
    value are kept, and the next non-flag token is still hidden, so
    ``--password --dataset <secret>`` and ``--dsn --password <secret>``
    both hide ``<secret>``. ``NAME = value`` split into three tokens is
    masked the same way as ``NAME=value``. ``--code-version`` is redacted
    before it is recorded.
    """
    masked: list[str] = []
    index = 0
    tokens = list(argv)
    pending_secret = False
    while index < len(tokens):
        token = tokens[index]
        if (
            not pending_secret
            and index + 2 < len(tokens)
            and tokens[index + 1] == "="
            and _ENV_NAME.fullmatch(token)
        ):
            masked.append(token)
            masked.append("=")
            masked.append(_mask_assigned_value(token, tokens[index + 2]))
            index += 3
            continue
        if pending_secret and not _is_option_token(token):
            masked.append(
                _mask_secret_slot(
                    token,
                    preserve_structured_secrets=preserve_structured_secrets,
                )
            )
            pending_secret = False
            index += 1
            continue
        if not token.startswith("-"):
            masked.append(_mask_plain_token(token))
            index += 1
            continue
        if _attached_short_w(token):
            masked.append(f"{token[:2]}***")
            pending_secret = False
            index += 1
            continue
        parts = _equals_parts(token)
        name = parts[0] if parts is not None else _flag_name(token)
        if _normalise_flag(name) in _CODE_VERSION_FLAGS:
            if parts is not None:
                masked.append(f"{parts[0]}={_mask_code_version_token(parts[1])}")
                index += 1
                continue
            masked.append(token)
            if index + 1 < len(tokens):
                masked.append(_mask_code_version_token(tokens[index + 1]))
                index += 2
            else:
                index += 1
            continue
        if split_commands and _normalise_flag(name) in _EXPORT_COMMAND_FLAGS:
            if parts is not None:
                masked.append(f"{parts[0]}={mask_command_string(parts[1])}")
                index += 1
                continue
            masked.append(token)
            if index + 1 < len(tokens):
                masked.append(mask_command_string(tokens[index + 1]))
                index += 2
            else:
                index += 1
            continue
        if _is_secret_flag(name):
            if parts is not None:
                masked.append(
                    f"{parts[0]}={_mask_secret_slot(parts[1], preserve_structured_secrets=preserve_structured_secrets)}"
                )
                index += 1
                continue
            masked.append(token)
            pending_secret = True
            index += 1
            continue
        masked.append(_mask_plain_token(token))
        index += 1
    return masked


def _join_masked_command(tokens: Sequence[str]) -> str:
    """Join masked tokens without quoting a token that has no whitespace.

    ``shlex.join`` quotes ``DATABASE_URL=postgresql://...``. The recorded
    command has to keep ``DATABASE_URL=`` at the start. A token that still
    contains whitespace is quoted.
    """
    if any(any(ch.isspace() for ch in token) for token in tokens):
        return shlex.join(tokens)
    return " ".join(tokens)


def mask_command_string(text: str) -> str:
    """Mask passwords in one command string, then join it again.

    ``shlex.split`` runs first. Masking before the split would turn
    ``--password='a secret'`` into ``--password=***`` plus a leftover word.
    An unmatched quote raises ``ValueError``; the whole command is then
    ``***``, because a whitespace split would keep the words after the first.
    A URL in a successfully split command keeps its host.
    """
    raw = text.strip()
    if not raw:
        return raw
    try:
        tokens = shlex.split(raw)
    except ValueError:
        return "***"
    if not tokens:
        return raw
    masked = mask_argv(
        tokens,
        split_commands=False,
        preserve_structured_secrets=True,
    )
    if masked == tokens:
        return raw
    return _join_masked_command(masked)


def format_invocation(module: str, argv: Sequence[str] | None, *, documented: str) -> str:
    """Rebuild ``python -m <module>`` plus the shlex-joined arguments.

    ``argv is None`` means a library call with no invocation. ``documented``
    is returned, which for this trainer is ``DOCUMENTED_COMMAND``. A list,
    including an empty list, is a real invocation. Passwords in the
    arguments are masked. The module name is masked again so a URL placed
    there cannot keep its password.
    """
    if argv is None:
        return documented
    masked = mask_argv(argv)
    text = f"python -m {module}"
    if masked:
        text = f"{text} {shlex.join(masked)}"
    return redact_secrets(text)


def resolve_code_version(explicit: str | None = None) -> str:
    """Return the code version written into the metrics JSON.

    An explicit ``--code-version`` is stripped, then redacted. A URL or
    ``key=value`` password is stored in that redacted form. Otherwise the
    value is kept only when it is hex of length 7–40 or
    ``v<major>.<minor>.<patch>`` with an optional ``-<n>-g<sha>``. Every
    other explicit value is ``unknown``, including ``not-a-sha``,
    ``library``, ``kept``, and ``letmein``.
    Otherwise this runs ``git rev-parse --short HEAD`` in the repo root.
    When git is missing, the directory is not a repository, the call exceeds
    five seconds, or the answer is not a hex SHA, the result is ``unknown``.
    A missing git does not raise.
    """
    if explicit is not None and explicit.strip():
        return _stored_code_version(explicit.strip())
    try:
        output = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=_REPO_ROOT,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
    except (subprocess.SubprocessError, OSError):
        return "unknown"
    sha = output.strip()
    if not _HEX_SHA.fullmatch(sha):
        return "unknown"
    return sha


def dataset_sidecar_path(dataset_path: Path) -> Path:
    """Return the ``<file>.meta.json`` path next to a dataset file.

    ``player_games.parquet`` becomes ``player_games.meta.json``. That is
    the same rule as ``build_dataset.metadata_path``. This module does not
    import ``build_dataset``, because that module imports the database client.
    """
    path = Path(dataset_path)
    if path.suffix == ".parquet":
        return path.with_suffix(".meta.json")
    return path.with_name(path.name + ".meta.json")


def read_sidecar_metadata(dataset_path: Path) -> dict[str, object] | None:
    """Load the dataset sidecar when it is a JSON object.

    A missing file, an unreadable file, or JSON that is not an object
    returns ``None``. Training still runs. The export command then comes
    from ``--dataset-export-command``, or stays null.
    """
    meta_path = dataset_sidecar_path(dataset_path)
    if not meta_path.is_file():
        return None
    try:
        loaded = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(loaded, dict):
        return None
    return {str(key): value for key, value in loaded.items()}


def _command_from_argv_list(argv: Sequence[object]) -> str | None:
    """Join a sidecar ``argv`` list. A non-string item returns ``None``."""
    tokens: list[str] = []
    for item in argv:
        if not isinstance(item, str):
            return None
        tokens.append(item)
    if not tokens:
        return None
    return redact_secrets(shlex.join(mask_argv(tokens)))


def command_from_metadata(meta: Mapping[str, object] | None) -> str | None:
    """Read the build_dataset command stored beside the input file.

    String keys, in order: ``dataset_export_command``, ``command``,
    ``export_command``. Then ``argv``, a list of strings. Passwords inside
    the value are masked. ``None`` means the sidecar did not record one.
    """
    if not meta:
        return None
    for key in _EXPORT_COMMAND_KEYS:
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return mask_command_string(value)
    argv = meta.get("argv")
    if isinstance(argv, list):
        return _command_from_argv_list(argv)
    return None


def _coerce_export_flag(value: object) -> bool | None:
    """Map a sidecar flag to true, false, or unknown.

    Real booleans are kept. The strings ``true``, ``1``, and ``yes`` are
    true. The strings ``false``, ``0``, and ``no`` are false. Any other
    value is unknown (``None``) and is not treated as true.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _TRUE_EXPORT_WORDS:
            return True
        if token in _FALSE_EXPORT_WORDS:
            return False
    return None


def _export_flag(meta: Mapping[str, object] | None, export_command: str | None) -> bool | None:
    """Whether the input file came from a database export.

    A boolean or a recognised string on the sidecar wins, including false.
    An unrecognised value is unknown and does not become true just because
    a command was recorded. With no sidecar value, a known export command
    means the file came from that export. Otherwise the answer is unknown
    (``None``), not a guess of false.
    """
    if meta is not None and "input_from_database_export" in meta:
        return _coerce_export_flag(meta["input_from_database_export"])
    if export_command:
        return True
    return None


def resolve_dataset_provenance(
    dataset_path: Path,
    cli_export_command: str | None = None,
) -> tuple[str | None, bool | None]:
    """Return ``(dataset_export_command, input_from_database_export)``.

    The sidecar command or argv is used when it is present. The CLI option
    is used only when the sidecar has neither. Both missing leaves the
    command null.
    """
    meta = read_sidecar_metadata(dataset_path)
    command = command_from_metadata(meta)
    if command is None and cli_export_command is not None and cli_export_command.strip():
        command = mask_command_string(cli_export_command)
    return command, _export_flag(meta, command)


def _stored_export_command(value: str | None) -> str | None:
    """Mask secrets in an export command. Blank becomes null."""
    if value is None or not value.strip():
        return None
    return mask_command_string(value)


def real_database_metrics_text(from_export: bool | None) -> str:
    """Status sentence. This process never queries a database."""
    if from_export is True:
        origin = "That file came from a database export."
    elif from_export is False:
        origin = "That file did not come from a database export."
    else:
        origin = "Whether that file came from a database export is not known."
    return "Scored from the input file. This process did not query a database. " + origin


def dataset_kind_note(from_export: bool | None) -> str:
    """Where the rows came from. This process never queries a database."""
    if from_export is True:
        origin = "The input file came from a database export."
    elif from_export is False:
        origin = "The input file did not come from a database export."
    else:
        origin = "It is not known whether the input file came from a database export."
    return (
        "Numbers in this file come from the input file. "
        "This process did not query a database. "
        + origin
    )


@dataclass(frozen=True, slots=True)
class FittedBaseline:
    """Models fit on the training columns that were not entirely missing.

    ``features_actually_fit`` is chosen from the training rows only. Validation
    and the side table are scored with that same list.
    ``features_dropped_all_missing_in_train`` names the headline columns that
    were NaN on every training row. A zero stays. A number that shows up only
    in validation does not put a dropped column back.
    """

    models: dict[str, object]
    features_actually_fit: tuple[str, ...]
    features_dropped_all_missing_in_train: tuple[str, ...]


# sklearn defaults, with early stopping forced off. "auto" would hold out
# part of a large training season. The 2025-26 season is never passed to fit.
REGRESSOR_PARAMS: dict[str, object] = {
    "loss": "squared_error",
    "learning_rate": 0.1,
    "max_iter": 100,
    "max_leaf_nodes": 31,
    "min_samples_leaf": 20,
    "l2_regularization": 0.0,
    "early_stopping": False,
}
CLASSIFIER_PARAMS: dict[str, object] = {
    "learning_rate": 0.1,
    "max_iter": 100,
    "max_leaf_nodes": 31,
    "min_samples_leaf": 20,
    "l2_regularization": 0.0,
    "early_stopping": False,
}


def _params(base: Mapping[str, object], seed: int) -> dict[str, object]:
    values = dict(base)
    values["random_state"] = seed
    return values


def _missing_columns(
    matrix: np.ndarray,
    names: Sequence[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split ``names`` into kept columns and columns that are all NaN.

    A column is missing when every row is NaN, or when the matrix has no
    rows. A zero is not missing. ``matrix`` must be the training matrix.
    This function does not look at validation.

    Returns:
        Kept names, then dropped names, each in ``names`` order.
    """
    kept: list[str] = []
    dropped: list[str] = []
    for index, name in enumerate(names):
        column = matrix[:, index]
        if column.size == 0 or bool(np.isnan(column).all()):
            dropped.append(name)
        else:
            kept.append(name)
    return tuple(kept), tuple(dropped)


def _take_columns(matrix: np.ndarray, names: Sequence[str], kept: Sequence[str]) -> np.ndarray:
    """Return ``matrix`` restricted to ``kept``, in that order.

    Raises:
        BaselineError: a name in ``kept`` is not a column of ``matrix``.
    """
    position = {name: index for index, name in enumerate(names)}
    missing = [name for name in kept if name not in position]
    if missing:
        raise BaselineError("scoring columns are not in the feature matrix: " + ", ".join(missing))
    indexes = [position[name] for name in kept]
    return matrix[:, indexes]


def load_dataset(path: Path) -> pd.DataFrame:
    """Load a dataset export.

    ``.parquet`` is the file ``build_dataset`` writes. ``.json`` is a list
    of row objects, or an object with a ``rows`` list. The JSON form is the
    checked-in synthetic fixture. This function does not open a database.

    Raises:
        BaselineError: the suffix is not ``.parquet`` or ``.json``, or the
            JSON is not a list of rows.
    """
    if path.suffix == ".parquet":
        return pd.read_parquet(path)
    if path.suffix == ".json":
        payload = json.loads(path.read_text(encoding="utf-8"))
        rows = payload["rows"] if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise BaselineError("dataset JSON must be a list of rows")
        return pd.DataFrame(rows)
    raise BaselineError("dataset must be a .parquet or .json file")


def load_prop_lines(path: Path | None) -> list[PropLine]:
    """Load grade lines. ``None`` means every row has no line.

    The file is a JSON list. A post-T row may be present; grading drops it.
    The file is not joined onto the feature matrix.

    Raises:
        BaselineError: the JSON is not a list, or one object is not a line.
    """
    if path is None:
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    rows = payload["lines"] if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise BaselineError("lines JSON must be a list")
    return [parse_prop_line(row) for row in rows]


def fit_baseline(train: pd.DataFrame, seed: int) -> FittedBaseline:
    """Fit one model per catalog market on ``train`` only.

    Sum-rule markets use ``HistGradientBoostingRegressor``. Double-double
    and triple-double use ``HistGradientBoostingClassifier``. The validation
    season is not an argument. Season 2026 and a non-pregame row are refused.

    A headline column that is NaN on every training row is left out of every
    model. The kept names travel with the models so a later score uses the
    same columns. The decision uses ``train`` only.

    Args:
        train: Headline training rows (season 2024, regular season, pregame).
        seed: ``random_state`` for every model.

    Returns:
        The fitted models and the column lists decided from ``train``.

    Raises:
        BaselineError: the season or the source is not the headline train
            set, every headline feature is missing, a sum-rule market has
            no labeled rows, or a yes/no market has only one class.
    """
    if train.empty:
        raise BaselineError("the training split has no rows")
    assert_seasons_for_fit(train["season"].tolist(), role="training")
    if not (train["info_source"].astype(str) == "pregame").all():
        raise BaselineError("training rows must be info_source pregame")
    if not (train["season_type"].astype(str) == "regular_season").all():
        raise BaselineError("training rows must be regular_season")
    full, names = feature_matrix(train)
    kept, dropped = _missing_columns(full, names)
    if not kept:
        raise BaselineError("every headline feature is missing on every training row")
    matrix = _take_columns(full, names, kept)
    fitted: dict[str, object] = {}
    for market in SUM_MARKETS:
        y = label_column(train, market)
        mask = ~np.isnan(y)
        if int(mask.sum()) == 0:
            raise BaselineError(f"{market} has no training labels")
        model = HistGradientBoostingRegressor(**_params(REGRESSOR_PARAMS, seed))
        model.fit(matrix[mask], y[mask])
        fitted[market] = model
    for market in BINARY_MARKETS:
        y = label_column(train, market)
        mask = ~np.isnan(y)
        classes = {int(value) for value in y[mask].tolist()}
        if classes != {0, 1}:
            raise BaselineError(f"{market} training labels must include both 0 and 1")
        model = HistGradientBoostingClassifier(**_params(CLASSIFIER_PARAMS, seed))
        model.fit(matrix[mask], y[mask].astype(int))
        fitted[market] = model
    return FittedBaseline(
        models=fitted,
        features_actually_fit=kept,
        features_dropped_all_missing_in_train=dropped,
    )


def _predict_regression(model: object, matrix: np.ndarray) -> np.ndarray:
    predicted = model.predict(matrix)  # type: ignore[attr-defined]
    return np.asarray(predicted, dtype=np.float64)


def _predict_probability(model: object, matrix: np.ndarray) -> np.ndarray:
    probabilities = model.predict_proba(matrix)  # type: ignore[attr-defined]
    classes = [int(value) for value in model.classes_]  # type: ignore[attr-defined]
    if 1 not in classes:
        raise BaselineError("classifier has no class 1")
    column = classes.index(1)
    return np.asarray(probabilities[:, column], dtype=np.float64)


def _score_frame(
    frame: pd.DataFrame,
    fitted: FittedBaseline,
    grouped_lines: Mapping[tuple[str, int, int, str], Sequence[PropLine]],
    train: pd.DataFrame,
    split_name: str,
) -> dict[str, dict[str, object]]:
    if frame.empty:
        return {}
    full, names = feature_matrix(frame)
    matrix = _take_columns(full, names, fitted.features_actually_fit)
    models = fitted.models
    markets: dict[str, dict[str, object]] = {}
    for market in SUM_MARKETS:
        markets[market] = score_regression(
            split=split_name,
            y=label_column(frame, market),
            predicted=_predict_regression(models[market], matrix),
            naive=naive_column(frame, market),
            lines=line_values_for_frame(frame, grouped_lines, market),
        )
    for market in BINARY_MARKETS:
        markets[market] = score_probability(
            split=split_name,
            y=label_column(frame, market),
            probability=_predict_probability(models[market], matrix),
            train_rate=positive_rate(label_column(train, market)),
            lines=line_values_for_frame(frame, grouped_lines, market),
        )
    return markets


def _row_counts(split: DatasetSplit, input_rows: int) -> dict[str, int]:
    return {
        "input_rows": input_rows,
        "train_rows": int(len(split.train)),
        "validation_rows_in_split": int(len(split.validation)),
        "side_rows_not_used_for_selection": int(len(split.side)),
        "excluded_season_2026_rows": int(len(split.excluded_season_2026)),
        "excluded_not_pregame_rows": int(len(split.excluded_not_pregame)),
        "ignored_other_rows": int(len(split.ignored_other)),
    }


def _season_used(frame: pd.DataFrame) -> list[int]:
    if frame.empty:
        return []
    return sorted({int(value) for value in frame["season"].tolist()})


def train_and_score(
    dataset: pd.DataFrame,
    lines: Sequence[PropLine],
    seed: int = SEED,
    *,
    command: str | None = None,
    code_version: str | None = None,
    dataset_export_command: str | None = None,
    input_from_database_export: bool | None = None,
) -> dict[str, object]:
    """Fit on the training season and score the validation season.

    The side table is scored with the already fitted model. Its numbers are
    not read back into the fit. This function never opens a database. The
    numbers come from ``dataset``. ``ran_against_database`` stays false,
    meaning this process did not query a database.
    ``input_from_database_export`` says whether that file was a database
    export, when the caller knows.

    Args:
        dataset: One player-game per row, in the export's column layout.
        lines: Grade lines. Post-T rows may be included; they are dropped
            per row inside the scorer.
        seed: Model seed. The synthetic card uses 158.
        command: Invocation recorded in the JSON. ``None`` is a library
            call with no argv and stores ``DOCUMENTED_COMMAND``.
        code_version: Short git SHA. ``None`` asks git, then ``unknown``.
        dataset_export_command: ``build_dataset`` command that wrote the
            input file. ``None`` when that command was not recorded.
        input_from_database_export: ``True`` or ``False`` when known.
            ``None`` when it is not known. A recorded export command with
            ``None`` is stored as ``True``.

    Returns:
        The metrics dict written to ``--out``.

    Raises:
        BaselineError: the split or the fit breaks a season or feature rule.
    """
    import sklearn

    split = split_dataset(dataset)
    fitted = fit_baseline(split.train, seed)
    grouped = index_prop_lines(lines)
    validation = _score_frame(split.validation, fitted, grouped, split.train, SPLIT_VALIDATION)
    side = _score_frame(split.side, fitted, grouped, split.train, SPLIT_SIDE)
    points_model = fitted.models["player_points"]
    train_seasons = _season_used(split.train)
    validation_seasons = _season_used(split.validation)
    used_later = any(season >= 2026 for season in train_seasons + validation_seasons)
    features = list(headline_feature_names())
    stored_export = _stored_export_command(dataset_export_command)
    from_export = input_from_database_export
    if from_export is None and stored_export is not None:
        from_export = True
    return {
        "ticket": "SPO-158",
        "model": "baseline_no_official_injury",
        "library": "scikit-learn",
        "library_version": sklearn.__version__,
        "python_version": sys.version.split()[0],
        "seed": seed,
        "command": command if command is not None else DOCUMENTED_COMMAND,
        "code_version": resolve_code_version(code_version),
        "dataset_export_command": stored_export,
        "t_rule": T_RULE_TEXT,
        "t_column": "as_of",
        "ran_against_database": False,
        "input_from_database_export": from_export,
        "real_database_metrics": real_database_metrics_text(from_export),
        "dataset_kind_note": dataset_kind_note(from_export),
        "split": {
            "train_season": 2024,
            "train_season_name": "2024-25",
            "validation_season": 2025,
            "validation_season_name": "2025-26",
            "excluded_season": 2026,
            "excluded_season_name": "2026-27",
            "headline_info_source": "pregame",
            "headline_season_type": "regular_season",
            "validation_used_for": "reporting_only",
            "train_seasons_present": train_seasons,
            "validation_seasons_present": validation_seasons,
            "season_2026_27_used_for_training_or_selection": used_later,
        },
        "rows": _row_counts(split, int(len(dataset))),
        "features": features,
        "feature_count": len(features),
        "features_dropped_all_missing_in_train": list(fitted.features_dropped_all_missing_in_train),
        "features_actually_fit": list(fitted.features_actually_fit),
        "excluded_features": list(excluded_feature_names()),
        "hyperparameters": {
            "regressor": _params(REGRESSOR_PARAMS, seed),
            "classifier": _params(CLASSIFIER_PARAMS, seed),
            "iterations_run": int(points_model.n_iter_),  # type: ignore[attr-defined]
            "selection": "none. Hyperparameters are fixed. The validation season is not searched.",
        },
        "markets": validation,
        "side_table_not_used_for_selection": {
            "not_used_for_selection": True,
            "split": SPLIT_SIDE,
            "row_count": int(len(split.side)),
            "markets": side,
        },
    }


def _json_ready(value: object) -> object:
    if isinstance(value, dict):
        return {str(key): _json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    if isinstance(value, (np.floating, float)):
        number = float(value)
        if math.isnan(number) or math.isinf(number):
            return None
        return number
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    return value


def write_metrics(payload: Mapping[str, object], path: Path) -> None:
    """Write the metrics JSON. Parent directories are created."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(_json_ready(payload), indent=2) + "\n"
    path.write_text(text, encoding="utf-8")


class _OutputPath(os.PathLike[str]):
    """``--out`` path. The file is written where the caller asked.

    ``str(path)`` is the shared redactor. ``f"{path}"`` is the provenance
    redactor, which is what ``wrote {path}`` prints. ``os.fspath(path)``
    and ``write_text`` use the original path. A password that is part of
    a directory name is still part of the path that is opened.

    This is not a ``pathlib.Path`` subclass. Python 3.11's ``Path`` has no
    ``_flavour``, and subclassing it raises ``AttributeError`` when the
    CLI parses ``--out``.
    """

    def __init__(self, value: str) -> None:
        self._path = Path(value)
        self._source = value

    def __fspath__(self) -> str:
        return os.fspath(self._path)

    def __str__(self) -> str:
        """Shared redactor. The opened path's non-scheme text stays.

        ``str(path)`` is what the third-pass hold compares to the path
        that was opened. ``pass=3``, ``token=abc``, and ``user:pw@host``
        are unchanged here. A scheme URL loses its password.
        """
        return redact_secrets(self._source)

    def __format__(self, spec: str) -> str:
        """Text of ``f"{path}"``, including the ``wrote`` line.

        This uses the provenance redactor, so a scheme-less
        ``user:password@host`` is not printed. The file is still written
        to the original path.
        """
        rendered = _redact_provenance(self._source)
        if spec:
            return format(rendered, spec)
        return rendered

    @property
    def parent(self) -> Path:
        """Directory that ``write_metrics`` creates before writing."""
        return self._path.parent

    def write_text(self, data: str, encoding: str | None = None) -> int:
        """Write the metrics JSON to the original path."""
        return self._path.write_text(data, encoding=encoding)


def output_path(value: str) -> _OutputPath:
    """Argparse type for ``--out``.

    The metrics file is written to ``value``. Masking applies only to the
    string form, which is what ``wrote <path>`` prints.
    """
    return _OutputPath(value)


def redacted_output_path(value: str) -> Path:
    """Return ``value`` with scheme-URL passwords removed.

    This is not the argparse type of ``--out``. It uses the shared
    redactor, so ``pass=3`` and ``12:30@venue`` stay. A ``postgresql://``
    password does not.
    """
    return Path(redact_secrets(value))


def build_parser() -> argparse.ArgumentParser:
    """Return the CLI parser."""
    parser = argparse.ArgumentParser(
        prog="python -m app.ml.train_baseline",
        description=(
            "Fit the pregame baseline on season 2024 and score season 2025. "
            "Prop lines are optional and are used only for grading."
        ),
    )
    parser.add_argument("--dataset", required=True, type=Path, help="Parquet export or JSON rows.")
    parser.add_argument(
        "--lines",
        type=Path,
        default=None,
        help="JSON prop lines for grading. Omit when no lines are available.",
    )
    parser.add_argument("--out", required=True, type=output_path, help="Metrics JSON path.")
    parser.add_argument("--seed", type=int, default=SEED, help="Model seed. Default: 158.")
    parser.add_argument(
        "--code-version",
        default=None,
        help=(
            "Short git SHA written into the metrics. "
            "Default: git rev-parse --short HEAD, or unknown when git cannot answer."
        ),
    )
    parser.add_argument(
        "--dataset-export-command",
        default=None,
        help=(
            "build_dataset command that wrote --dataset. "
            "Used only when the sidecar has no command or argv. "
            "A password in the value is masked."
        ),
    )
    return parser


def _input_file_clause(metrics: Mapping[str, object]) -> str:
    """One clause for stdout. It does not say the run is still pending."""
    flag = metrics.get("input_from_database_export")
    if flag is True:
        return "input file is a database export; this process did not query a database"
    if flag is False:
        return "input file is not a database export; this process did not query a database"
    return "input file only; this process did not query a database"


def _summary_line(metrics: Mapping[str, object]) -> str:
    markets = metrics["markets"]
    if not isinstance(markets, dict) or "player_points" not in markets:
        return "no player_points validation rows"
    points = markets["player_points"]
    if not isinstance(points, dict):
        return "no player_points validation rows"
    return (
        f"player_points {points['split']} MAE {points['mae']} "
        f"on {points['mae_row_count']} rows; "
        f"lines {points['rows_with_usable_line']}/{points['rows_scored']}; "
        f"hit rate {points['hit_rate']} on {points['hit_rate_row_count']} rows; "
        f"{_input_file_clause(metrics)}"
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entry. Returns 0 on success and 1 on a data error."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    # ``None`` is a real process invocation: argparse already read sys.argv.
    # A list passed by a caller is that caller's argv, not the documented example.
    invocation = list(sys.argv[1:]) if argv is None else list(argv)
    try:
        dataset = load_dataset(args.dataset)
        lines = load_prop_lines(args.lines)
        export_command, from_export = resolve_dataset_provenance(
            args.dataset,
            cli_export_command=args.dataset_export_command,
        )
        metrics = train_and_score(
            dataset,
            lines,
            seed=args.seed,
            command=format_invocation(
                "app.ml.train_baseline",
                invocation,
                documented=DOCUMENTED_COMMAND,
            ),
            code_version=args.code_version,
            dataset_export_command=export_command,
            input_from_database_export=from_export,
        )
        write_metrics(metrics, args.out)
    except (BaselineError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 1
    print(_summary_line(metrics))
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
