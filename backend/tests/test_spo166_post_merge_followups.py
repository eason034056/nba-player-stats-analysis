"""Follow-ups after the provenance and two-season retrain merges.

Sentinels are fake. Nothing here is a live credential.
"""

from __future__ import annotations

import inspect
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from app.ml.ablation_injury import main as ablation_main
from app.ml.ablation_openers import OpenerAblationError, _assert_shared_values
from app.ml.baseline import headline_feature_names
from app.ml.labels import label_column_names
from app.ml import retrain_two_seasons
from app.ml.retrain_two_seasons import RetrainError, as_date, main as retrain_main
from app.ml.retrain_two_seasons import split_two_seasons
from app.ml.train_baseline import (
    format_invocation,
    main as train_main,
    mask_argv,
    resolve_code_version,
)

ENV = "qa-env-sentinel"
DOCUMENTED = "fallback"


def test_code_version_newline_agrees_in_the_field_and_the_command() -> None:
    """``v1.2.3`` plus a newline is the tag in the field and in the command."""
    assert resolve_code_version("v1.2.3\n") == "v1.2.3"
    command = format_invocation(
        "app.ml.train_baseline",
        ["--code-version", "v1.2.3\n"],
        documented=DOCUMENTED,
    )
    assert "v1.2.3" in command
    assert "\n" not in command
    assert resolve_code_version("v1.2.3\nletmein") == "unknown"
    rejected = format_invocation(
        "app.ml.train_baseline",
        ["--code-version", "v1.2.3\nletmein"],
        documented=DOCUMENTED,
    )
    assert "letmein" not in rejected


def test_plural_secret_env_names_are_masked() -> None:
    """``MY_API_KEYS`` and plural secret parts lose the value. Ordinary names stay."""
    masked = mask_argv([f"MY_API_KEYS={ENV}"])[0]
    assert ENV not in masked
    assert masked.startswith("MY_API_KEYS=")
    for name in ("MY_PASSWORDS", "MY_TOKENS", "MY_SECRETS", "APIKEYS"):
        assert ENV not in mask_argv([f"{name}={ENV}"])[0]
    for name in ("PRIMARY_KEY", "PRIMARY_KEYS", "DONKEY", "MY_TOKENIZER", "PASSWORDLESS"):
        assert mask_argv([f"{name}=3"])[0] == f"{name}=3"


def test_failed_out_writers_use_provenance_redaction() -> None:
    """The trainer and the ablation print the provenance redactor, not the scheme-only one."""
    assert "_redact_provenance(str(exc))" in inspect.getsource(train_main)
    assert "_redact_provenance(str(exc))" in inspect.getsource(ablation_main)
    assert "_redact_provenance(str(exc))" in inspect.getsource(retrain_main)


def test_shared_values_helper_names_the_missing_column() -> None:
    """A column present only on strict is ``OpenerAblationError`` naming that column."""
    strict = pd.DataFrame({"season": [2025], "notes": ["a"]})
    flag_on = pd.DataFrame({"season": [2025]})
    with pytest.raises(OpenerAblationError, match="flag_on dataset is missing column notes"):
        _assert_shared_values(strict, flag_on, "training")


def _split_row(**overrides: object) -> dict[str, object]:
    """One pregame row with every column the split requires."""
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


def test_split_two_seasons_requires_league_nba() -> None:
    """NBA rows still split. Any other league raises and names ``nba``."""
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
    mixed = pd.DataFrame(
        [
            _split_row(league="wnba", season=2024, date="2025-01-10", bdl_game_id=1),
            _split_row(season=2025, date="2026-02-01", bdl_game_id=2),
        ]
    )
    with pytest.raises(RetrainError, match="league == 'nba'"):
        split_two_seasons(mixed, cutoff)


def test_as_date_uses_the_utc_day_for_an_aware_datetime() -> None:
    """An aware value uses the UTC day. A date string keeps the written day."""
    utc_tip = datetime(2026, 1, 16, 3, 0, tzinfo=timezone.utc)
    new_york_tip = datetime(2026, 1, 15, 22, 0, tzinfo=ZoneInfo("America/New_York"))
    assert as_date(utc_tip) == date(2026, 1, 16)
    assert as_date(new_york_tip) == date(2026, 1, 16)
    assert as_date(datetime(2026, 1, 15, 22, 0)) == date(2026, 1, 15)
    assert as_date(date(2026, 1, 15)) == date(2026, 1, 15)
    assert as_date("2026-01-15") == date(2026, 1, 15)
    assert as_date("2026-01-15T03:00:00+00:00") == date(2026, 1, 15)


def test_as_date_callers_read_the_date_column_not_the_tip() -> None:
    """No call passes ``datetime_utc``. Each one reads the ``date`` column.

    An aware US evening tip is the next UTC day. Stored ``games.date`` is
    the day the split must use.
    """
    for line in inspect.getsource(retrain_two_seasons).splitlines():
        if "as_date(" not in line or line.strip().startswith("def as_date"):
            continue
        assert "datetime_utc" not in line
        assert '["date"]' in line or "['date']" in line
