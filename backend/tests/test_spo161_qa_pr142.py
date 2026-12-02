"""QA checks for the SPO-161 flag that the first test file did not reach.

The digest below is the flag-off feature rows. QA compared that output with
``a6da92b`` and it matched. Deleting a named raise in ``ablation_openers``
makes one of these tests fail.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from datetime import UTC, date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

import app.ml.ablation_openers as openers
from app.ml.ablation_openers import OpenerAblationError, date_cluster_bootstrap_delta, run_openers
from app.ml.baseline import DatasetSplit, line_visible_at_t, split_dataset
from app.ml.game_odds import opening_odds_features
from app.ml.load import GAME_ODDS_SQL, GameOddsRecord
from app.ml.placeholder_openers import placeholder_opener_admitted
from app.ml.sources import SourceError, opening_game_odds_visible
from tests.spo161_rows import build_pair

TIP = datetime(2025, 12, 20, 0, 30, tzinfo=UTC)
T = TIP - timedelta(hours=3)
ERA = date(2026, 1, 1)
GAME_DATE = date(2025, 12, 20)
NEW_YORK = ZoneInfo("America/New_York")
FLAG_OFF_ROW_HASH = "3bd9bbd03d062c4e69a2eaf1092352b4a26e8774863d7aa0e1c81c8a8955c99d"


def _line(book: str, stamp: datetime | None, spread: float, total: float, kind: str = "opening") -> GameOddsRecord:
    return GameOddsRecord(
        league="nba",
        bdl_game_id=1,
        book_key=book,
        snapshot_kind=kind,
        snapshot_at=stamp,
        spread_home_value=spread,
        total_value=total,
    )


def _features(rows: list[GameOddsRecord]) -> dict[str, object]:
    return opening_odds_features(rows, league="nba", bdl_game_id=1, is_home=True, as_of=T)


def _frames() -> tuple[pd.DataFrame, pd.DataFrame]:
    strict, flag_on = build_pair()
    return pd.DataFrame(strict), pd.DataFrame(flag_on)


def _leak_2026(frame: pd.DataFrame) -> DatasetSplit:
    """Return the real split, then put season 2026 into the training frame."""
    split = split_dataset(frame)
    train = split.validation.copy()
    train["season"] = 2026
    return DatasetSplit(
        train=train,
        validation=split.validation,
        side=split.side,
        excluded_season_2026=split.excluded_season_2026,
        excluded_not_pregame=split.excluded_not_pregame,
        ignored_other=split.ignored_other,
    )


def test_flag_off_feature_hash_matches_the_parent() -> None:
    """Flag off at T, at tip, one microsecond later, and closing."""
    payload = {
        "at_t": _features([_line("draftkings", T, -4, 220)]),
        "at_tip": _features([_line("draftkings", TIP, -3, 210)]),
        "tip_plus_1us": _features([_line("draftkings", TIP + timedelta(microseconds=1), -3, 210)]),
        "closing_at_t": _features([_line("draftkings", T, -4, 220, "closing")]),
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    assert hashlib.sha256(blob.encode()).hexdigest() == FLAG_OFF_ROW_HASH
    assert payload["at_t"]["opening_books"] == 1
    assert payload["at_tip"]["opening_books"] == 0
    assert payload["tip_plus_1us"]["opening_books"] == 0
    assert payload["closing_at_t"]["opening_books"] == 0


def test_exact_tip_is_the_same_instant_in_four_zones() -> None:
    stamps = (
        TIP,
        datetime(2025, 12, 19, 19, 30, tzinfo=NEW_YORK),
        datetime(2025, 12, 20, 6, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))),
        datetime(2025, 12, 19, 16, 30, tzinfo=timezone(timedelta(hours=-8))),
    )
    for stamp in stamps:
        assert stamp.astimezone(UTC) == TIP
        assert opening_game_odds_visible(
            snapshot_kind="opening",
            snapshot_at=stamp,
            as_of=T,
            admit_placeholder_openers=True,
            tip=TIP,
            game_date=GAME_DATE,
            placeholder_era_before=ERA,
        )


def test_one_microsecond_off_and_naive_timestamps_are_rejected() -> None:
    for stamp in (TIP - timedelta(microseconds=1), TIP + timedelta(microseconds=1)):
        assert (
            opening_game_odds_visible(
                snapshot_kind="opening",
                snapshot_at=stamp,
                as_of=T,
                admit_placeholder_openers=True,
                tip=TIP,
                game_date=GAME_DATE,
                placeholder_era_before=ERA,
            )
            is False
        )
    naive = datetime(2025, 12, 20, 0, 30)
    with pytest.raises(SourceError, match="timezone-aware"):
        opening_game_odds_visible(snapshot_kind="opening", snapshot_at=naive, as_of=T)
    with pytest.raises(SourceError, match="timezone-aware"):
        opening_game_odds_visible(snapshot_kind="opening", snapshot_at=T, as_of=naive)
    with pytest.raises(SourceError, match="timezone-aware"):
        opening_game_odds_visible(
            snapshot_kind="opening",
            snapshot_at=TIP,
            as_of=T,
            admit_placeholder_openers=True,
            tip=naive,
            game_date=GAME_DATE,
            placeholder_era_before=ERA,
        )


def test_era_follows_the_game_date_not_the_utc_day() -> None:
    """22:00 America/New_York on Dec 31 is 03:00 UTC on Jan 1."""
    tip = datetime(2026, 1, 1, 3, 0, tzinfo=UTC)
    assert tip.astimezone(NEW_YORK) == datetime(2025, 12, 31, 22, 0, tzinfo=NEW_YORK)
    assert opening_game_odds_visible(
        snapshot_kind="opening",
        snapshot_at=tip,
        as_of=tip - timedelta(hours=3),
        admit_placeholder_openers=True,
        tip=tip,
        game_date=date(2025, 12, 31),
        placeholder_era_before=ERA,
    )
    assert (
        opening_game_odds_visible(
            snapshot_kind="opening",
            snapshot_at=tip,
            as_of=tip - timedelta(hours=3),
            admit_placeholder_openers=True,
            tip=tip,
            game_date=date(2026, 1, 1),
            placeholder_era_before=ERA,
        )
        is False
    )


def test_prop_odds_stay_out_of_the_game_odds_path() -> None:
    assert (
        placeholder_opener_admitted(
            source="player_prop_snapshots",
            snapshot_kind="opening",
            snapshot_at=TIP,
            tip=TIP,
            game_date=GAME_DATE,
            era_before=ERA,
        )
        is False
    )
    assert "player_prop" not in GAME_ODDS_SQL
    assert "game_odds_snapshots" in GAME_ODDS_SQL
    assert line_visible_at_t(TIP, T) is False
    source = inspect.getsource(line_visible_at_t)
    assert "placeholder" not in source
    assert "admit_placeholder_openers" not in source


def test_missing_shared_column_names_the_column() -> None:
    strict, flag_on = _frames()
    strict = strict.copy()
    strict["scratch_note"] = "same"
    with pytest.raises(OpenerAblationError, match="missing column scratch_note"):
        run_openers(strict, flag_on, [], draws=5)


def test_naive_readiness_mismatch_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {"calls": 0}

    def ready(frame: pd.DataFrame) -> np.ndarray:
        seen["calls"] += 1
        mask = np.ones(len(frame), dtype=bool)
        if seen["calls"] >= 2:
            mask[0] = False
        return mask

    monkeypatch.setattr(openers, "_naive_ready", ready)
    strict, flag_on = _frames()
    with pytest.raises(OpenerAblationError, match="naive readiness differs"):
        run_openers(strict, flag_on, [], draws=5)


def test_a_2026_training_season_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(openers, "assert_frame_allowed", lambda *args, **kwargs: None)
    monkeypatch.setattr(openers, "split_dataset", _leak_2026)
    monkeypatch.setattr(openers, "_excluded_count", lambda frame: 0)
    strict, flag_on = _frames()
    with pytest.raises(OpenerAblationError, match="2026-27 was used for training or selection"):
        run_openers(strict, flag_on, [], draws=5)


def test_a_2026_row_count_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(openers, "assert_frame_allowed", lambda *args, **kwargs: None)
    monkeypatch.setattr(openers, "split_dataset", _leak_2026)
    monkeypatch.setattr(openers, "_season_list", lambda frame: [2024])
    strict, flag_on = _frames()
    with pytest.raises(OpenerAblationError, match="2026-27 was used for training or selection"):
        run_openers(strict, flag_on, [], draws=5)


def test_empty_train_names_the_excluded_season() -> None:
    strict, flag_on = _frames()
    only = strict.loc[strict["season"] == 2026].reset_index(drop=True)
    other = flag_on.loc[flag_on["season"] == 2026].reset_index(drop=True)
    with pytest.raises(OpenerAblationError, match="2026-27 is excluded and is not a training set"):
        run_openers(only, other, [], draws=5)


def test_bootstrap_seed_158_ci_is_pinned() -> None:
    dates = [f"2025-02-{day:02d}" for day in range(1, 9) for _ in range(2)]
    left = np.array([index * 0.37 for index in range(16)])
    right = np.array([((index * 3) % 7) * 0.2 for index in range(16)])
    pinned = date_cluster_bootstrap_delta(dates, left, right, draws=80, seed=158)
    assert pinned["ci_low"] == 1.0298125
    assert pinned["seed"] == 158
    assert pinned["draws"] == 80
    shifted = date_cluster_bootstrap_delta(dates, left, right, draws=80, seed=159)
    assert shifted["ci_low"] != pinned["ci_low"]


def test_bootstrap_point_must_match_the_scored_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    def shifted(dates, left, right, *, draws, seed):
        block = date_cluster_bootstrap_delta(dates, left, right, draws=draws, seed=seed)
        block["point"] = float(block["point"]) + 5.0
        return block

    monkeypatch.setattr(openers, "date_cluster_bootstrap_delta", shifted)
    strict, flag_on = _frames()
    with pytest.raises(OpenerAblationError, match="does not match"):
        run_openers(strict, flag_on, [], draws=20)


def test_live_at_the_tip_stays_out() -> None:
    assert (
        opening_game_odds_visible(
            snapshot_kind="live",
            snapshot_at=TIP,
            as_of=T,
            admit_placeholder_openers=True,
            tip=TIP,
            game_date=GAME_DATE,
            placeholder_era_before=ERA,
        )
        is False
    )
