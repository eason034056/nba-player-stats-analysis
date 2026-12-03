"""QA probes for PR 149 (SPO-166) at cd8fba9.

Sentinels are fake. Nothing here is a live credential or a copied feed.
Run from ``backend/``::

    python -m pytest tests/test_pr149_qa.py --tb=short -q
"""

from __future__ import annotations

import os
import shlex
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from app.dsn import redact_scheme_secrets, redact_secrets
from app.ml.ablation_injury import main as ablation_main
from app.ml.baseline import headline_feature_names
from app.ml.labels import label_column_names
from app.ml.retrain_two_seasons import RetrainError, as_date, main as retrain_main
from app.ml.retrain_two_seasons import split_two_seasons
from app.ml.train_baseline import (
    _redact_provenance,
    format_invocation,
    main as train_main,
    output_path,
    resolve_code_version,
    write_metrics,
)

# All letters, so the dotted-host exemption can see it. Not a real secret.
ALPHA = "qalettersecret"
# A digit, so the all-letter exemption does not apply.
MIXED = "qa9mixed"
# Long digit run. A jersey is one or two digits; this is a numeric password.
DIGITS = "24681357"
DOCUMENTED = "fallback"


def _names(pairs: list[tuple[str, str, str]]) -> list[str]:
    """Case names whose sentinel is still in the redacted text. Names only."""
    return [name for name, secret, text in pairs if secret in text]


def _split_row(**overrides: object) -> dict[str, object]:
    """One pregame row with every column ``split_two_seasons`` requires.

    ``overrides`` replaces any of those columns. The defaults are league
    ``nba``, season 2024, and a date inside that season.
    """
    row: dict[str, object] = {
        name: 0 for name in (*headline_feature_names(), *label_column_names())
    }
    row.update(
        {
            "league": "nba",
            "season": 2024,
            "date": "2025-01-10",
            "bdl_game_id": 1,
            "bdl_player_id": 2,
            "info_source": "pregame",
            "season_type": "regular_season",
            "as_of": "2025-01-10T00:00:00+00:00",
        }
    )
    row.update(overrides)
    return row


def _raise_oserror(secret: str, tmp_path: Path) -> OSError:
    """The errno text of ``mkdir`` on a file, with ``user:secret@db.internal``.

    The parent path ends at the host. Python quotes that path, so the
    character after the host is a quote, not ``/`` and not ``:``.
    """
    root = tmp_path / "errno-root"
    root.mkdir(parents=True, exist_ok=True)
    blocked = root / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    parent = blocked / f"ml_user:{secret}@db.internal"
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return exc
    raise AssertionError("mkdir on a file should fail")


def test_str_path_matches_the_opened_file(tmp_path: Path) -> None:
    """``str(path)`` is the scheme-only redactor, so ``:`` and ``@`` stay.

    The file is written at that same path. ``f"{path}"`` uses the wider
    redactor, so the all-letter sentinel is absent from the wrote line
    when a slash follows the host.
    """
    raw = str(tmp_path / f"ml_user:{ALPHA}@db.internal" / "12:30@venue" / "pass=3" / "out.json")
    parsed = output_path(raw)
    assert str(parsed) == raw
    assert os.fspath(parsed) == raw
    assert redact_scheme_secrets(raw) == raw
    write_metrics({"ok": True}, parsed)
    assert Path(raw).is_file()
    showed = f"wrote {parsed}"
    assert ALPHA not in showed
    assert "db.internal" in showed


def test_scheme_only_redactor_keeps_clocks_and_drops_scheme_passwords() -> None:
    """Clocks, jerseys, and ``pass=3`` stay. A scheme URL and ``password=`` do not."""
    kept = (
        "12:30@venue",
        "player:23@team",
        "pass=3",
        "token=abc",
        f"ml_user:{ALPHA}@db.internal",
    )
    for text in kept:
        assert redact_scheme_secrets(text) == text
    scheme = f"postgresql://ml_user:{ALPHA}@db.internal:5432/nba"
    assert ALPHA not in redact_scheme_secrets(scheme)
    assert ALPHA not in redact_scheme_secrets(f"password={ALPHA}")


def test_clocks_emails_ports_and_ipv6() -> None:
    """Clocks and plain addresses stay. A port, a path, or an IPv6 host is masked.

    ``Alice:bob@example.com`` is masked. It is not a plain email: the colon
    makes it the same shape as a letter password on a dotted host.
    """
    kept = (
        ("clock", "12:30", "meet at 12:30@venue"),
        ("labeled-clock", "7:30", "tipoff:7:30@venue"),
        ("jersey", "23", "player:23@team"),
        ("plain-email", "alice@example.com", "write alice@example.com"),
        ("mailto-dotted", "mailto:user@example.com", "mailto:user@example.com"),
    )
    assert _names([(name, secret, redact_secrets(text)) for name, secret, text in kept]) == [
        name for name, _secret, _text in kept
    ]
    # The names above are supposed to remain. ``_names`` returns every name
    # whose sentinel is still present, so a keep is the full name list.
    masked = (
        ("port", ALPHA, f"ml_user:{ALPHA}@db.example.com:5432/nba"),
        ("path", ALPHA, f"ml_user:{ALPHA}@db.example.com/nba"),
        ("ipv6-bracket", ALPHA, f"ml_user:{ALPHA}@[2001:db8::1]:5432"),
        ("ipv6-bare", ALPHA, f"ml_user:{ALPHA}@2001:db8::1"),
        ("mixed-dotted", MIXED, f"ml_user:{MIXED}@db.example.com"),
        ("localhost", ALPHA, f"ml_user:{ALPHA}@localhost"),
        ("scheme", ALPHA, f"postgresql://ml_user:{ALPHA}@db.example.com/nba"),
        ("log-mixed", MIXED, f"ERROR connect ml_user:{MIXED}@db.example.com"),
        ("colon-address", "bob", "Alice:bob@example.com"),
    )
    assert _names([(name, secret, redact_secrets(text)) for name, secret, text in masked]) == []


def test_all_letter_password_on_a_dotted_host_is_masked() -> None:
    """``letter:letters@dotted`` with no port and no path is still a password.

    ``12:30@venue`` never matches the scheme-less pattern, because the user
    must start with a letter. ``Alice:bob@example.com`` is not an email
    address. A realistic all-letter password on a dotted host has the same
    shape, including an IPv4 host and a query string.
    """
    samples = (
        ("host.dotted", f"ml_user:{ALPHA}@host.dotted"),
        ("dns", f"ml_user:{ALPHA}@db.example.com"),
        ("ipv4", f"ml_user:{ALPHA}@10.1.2.3"),
        ("query", f"ml_user:{ALPHA}@db.example.com?sslmode=require"),
        ("log", f"ERROR connect ml_user:{ALPHA}@db.example.com"),
    )
    leaked = _names([(name, ALPHA, redact_secrets(text)) for name, text in samples])
    assert leaked == []


def test_oserror_all_letter_password_stays_out_of_the_redactors(tmp_path: Path) -> None:
    """The failed-``--out`` errno text ends at the host, then a quote.

    That tail is not ``:`` or ``/``, so an all-letter exemption would
    leave the sentinel in both redactors. The quote is the real OSError
    shape, not a hand-built substring.
    """
    exc = _raise_oserror(ALPHA, tmp_path)
    text = str(exc)
    leaked = [
        name
        for name, redacted in (
            ("redact_secrets", redact_secrets(text)),
            ("provenance", _redact_provenance(text)),
        )
        if ALPHA in redacted
    ]
    assert leaked == []


def test_digit_password_with_a_port_is_masked() -> None:
    """A long digit password is not a jersey, and a port is not a clock."""
    samples = (
        ("port", f"ml_user:{DIGITS}@db.example.com:5432/nba"),
        ("dotted", f"ml_user:{DIGITS}@db.example.com"),
    )
    assert _names([(name, DIGITS, redact_secrets(text)) for name, text in samples]) == []
    assert redact_secrets("player:23@team") == "player:23@team"


def test_password_with_at_or_colon_is_fully_masked() -> None:
    """A ``@`` or ``:`` inside the password must not leave either half behind."""
    prefix = "qaprefix"
    suffix = "qasuffix"
    at_text = redact_secrets(f"ml_user:{prefix}@{suffix}@host.example.com/db")
    colon_text = redact_secrets(f"ml_user:{prefix}:{suffix}@host.example.com/db")
    left = [name for name, text in (("at-prefix", at_text), ("at-suffix", at_text), ("colon-prefix", colon_text), ("colon-suffix", colon_text)) if (prefix if "prefix" in name else suffix) in text]
    assert left == []


def test_cli_stderr_hides_the_oserror_password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Train, ablation, and retrain print the provenance redactor on OSError."""
    exc = _raise_oserror(ALPHA, tmp_path)

    def explode(_path: Path) -> None:
        raise exc

    monkeypatch.setattr("app.ml.train_baseline.load_dataset", explode)
    monkeypatch.setattr("app.ml.ablation_injury.load_dataset", explode)
    monkeypatch.setattr("app.ml.retrain_two_seasons.load_dataset", explode)
    assert train_main(["--dataset", "rows.json", "--out", str(tmp_path / "a.json")]) == 1
    assert ablation_main(["--dataset", "rows.json", "--out", str(tmp_path / "b.json")]) == 1
    assert (
        retrain_main(
            [
                "--dataset",
                "a.parquet",
                "--dataset-placeholder",
                "b.parquet",
                "--dataset-exclude-props-at-t",
                "c.parquet",
                "--out",
                str(tmp_path / "d.json"),
                "--report",
                str(tmp_path / "d.md"),
            ]
        )
        == 1
    )
    err = capsys.readouterr().err
    leaked = ALPHA in err
    assert leaked is False


def test_hyphen_password_is_absent_from_the_real_oserror(tmp_path: Path) -> None:
    """The sentinel shape the PR already locks stays masked on a real OSError."""
    secret = "qa-hyphen"
    text = str(_raise_oserror(secret, tmp_path))
    assert secret not in redact_secrets(text)
    assert secret not in _redact_provenance(text)


def test_newline_tag_is_the_command_token_and_a_smuggled_word_is_absent() -> None:
    """``v1.2.3`` plus a newline is the tag in the field and the command token.

    A newline with more text after it is ``unknown`` in the field and
    ``***`` in the command. The smuggled word is absent.
    """
    field = resolve_code_version("v1.2.3\n")
    command = format_invocation(
        "app.ml.train_baseline",
        ["--code-version", "v1.2.3\n"],
        documented=DOCUMENTED,
    )
    assert field == "v1.2.3"
    assert "\n" not in command
    tokens = shlex.split(command)
    assert "v1.2.3" in tokens
    assert "v1.2.3\n" not in tokens
    smuggled = format_invocation(
        "app.ml.train_baseline",
        ["--code-version", "v1.2.3\nletmein"],
        documented=DOCUMENTED,
    )
    assert resolve_code_version("v1.2.3\nletmein") == "unknown"
    assert "letmein" not in smuggled
    assert "***" in shlex.split(smuggled)
    assert resolve_code_version("v1.2.3\r\n") == "v1.2.3"


def test_split_rejects_wnba_in_either_row_and_rejects_nba_spelling() -> None:
    """WNBA raises. Uppercase ``NBA``, blank, and missing values raise too.

    The check runs on the whole frame before any row is dropped. An empty
    frame still fails closed later in the split.
    """
    cutoff = date(2026, 1, 15)
    nba = pd.DataFrame(
        [
            _split_row(season=2024, date="2025-01-10", bdl_game_id=1),
            _split_row(season=2025, date="2026-02-01", bdl_game_id=2),
        ]
    )
    split = split_two_seasons(nba, cutoff)
    assert len(split.train) == 1
    assert len(split.validation) == 1

    def raises(frame: pd.DataFrame) -> str:
        with pytest.raises(RetrainError) as caught:
            split_two_seasons(frame, cutoff)
        return str(caught.value)

    last = raises(
        pd.DataFrame(
            [
                _split_row(season=2024, date="2025-01-10", bdl_game_id=1),
                _split_row(league="wnba", season=2025, date="2026-02-01", bdl_game_id=2),
            ]
        )
    )
    assert "wnba" in last
    assert "nba" in last
    first = raises(
        pd.DataFrame(
            [
                _split_row(league="wnba", season=2024, date="2025-01-10", bdl_game_id=1),
                _split_row(season=2025, date="2026-02-01", bdl_game_id=2),
            ]
        )
    )
    assert "wnba" in first
    upper = raises(pd.DataFrame([_split_row(league="NBA")]))
    assert "NBA" in upper
    for bad in ("", "nba ", None, float("nan"), pd.NA):
        message = raises(pd.DataFrame([_split_row(league=bad)]))
        assert "nba" in message
    with pytest.raises(RetrainError):
        split_two_seasons(nba.iloc[0:0].copy(), cutoff)


def test_as_date_edges_for_offsets_strings_and_missing_values() -> None:
    """Aware values use the UTC day. Strings, naive values, and dates keep the written day.

    19:00 in New York is 00:00 UTC the next day. 18:59 stays on the written
    day. The same New York evening written as text keeps 15 January.
    Missing values raise.
    """
    ny = ZoneInfo("America/New_York")
    assert as_date(datetime(2026, 1, 15, 19, 0, tzinfo=ny)) == date(2026, 1, 16)
    assert as_date(datetime(2026, 1, 15, 18, 59, tzinfo=ny)) == date(2026, 1, 15)
    assert as_date(datetime(2026, 1, 15, 19, 0, tzinfo=ZoneInfo("America/Los_Angeles"))) == date(2026, 1, 16)
    assert as_date(datetime(2026, 1, 16, 0, 30, tzinfo=timezone(timedelta(hours=1)))) == date(2026, 1, 15)
    assert as_date(datetime(2026, 1, 15, 22, 0)) == date(2026, 1, 15)
    assert as_date("2026-01-15T22:00:00-05:00") == date(2026, 1, 15)
    assert as_date("2026-01-15 22:00:00-05:00") == date(2026, 1, 15)
    assert as_date(pd.Timestamp("2026-01-15")) == date(2026, 1, 15)
    assert as_date(pd.Timestamp("2026-01-15T22:00:00-05:00")) == date(2026, 1, 16)
    assert as_date(np.datetime64("2026-01-15")) == date(2026, 1, 15)
    assert as_date(np.datetime64("2026-01-15T22:00:00")) == date(2026, 1, 15)
    assert as_date(datetime(2026, 3, 8, 2, 30, tzinfo=ny)) == date(2026, 3, 8)
    assert as_date(datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=ny)) == date(2026, 11, 1)
    for missing in (None, pd.NaT, pd.NA, float("nan"), "", np.datetime64("NaT", "ns")):
        with pytest.raises(RetrainError):
            as_date(missing)


def test_parquet_date_roundtrip_keeps_the_written_day(tmp_path: Path) -> None:
    """A Python ``date`` written to Parquet comes back as that calendar day."""
    frame = pd.DataFrame({"date": [date(2026, 1, 15)]})
    path = tmp_path / "dates.parquet"
    frame.to_parquet(path, index=False)
    cell = pd.read_parquet(path)["date"].iloc[0]
    assert as_date(cell) == date(2026, 1, 15)
