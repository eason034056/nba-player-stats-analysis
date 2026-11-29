"""SPO-161 placeholder-era game-odds openers.

Flag off matches the strict ``snapshot_at <= T`` rule. Flag on admits an
opening game-odds row only when its timestamp equals the real tip and the
game date is before the era cutoff. Prop odds stay out. The ablation fixture
is synthetic.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from app.ml.ablation_openers import (
    OpenerAblationError,
    date_cluster_bootstrap_delta,
    main,
    rows_gaining_game_odds_feature,
    run_openers,
)
from app.ml.absence import ABSENCE_FEATURE_COLUMNS
from app.ml.baseline import line_visible_at_t
from app.ml.build_dataset import assemble_dataset, build_parser
from app.ml.game_odds import GameOddsError, opening_odds_features
from app.ml.labels import CATALOG_MARKETS
from app.ml.load import ActualRecord, GameOddsRecord, GameRecord, StatRecord
from app.ml.placeholder_openers import (
    DEFAULT_PLACEHOLDER_ERA_BEFORE,
    placeholder_opener_admitted,
)
from app.ml.sources import SourceError, opening_game_odds_visible
from tests.spo161_rows import PLAYER, build_pair

TIP = datetime(2025, 12, 20, 0, 30, tzinfo=UTC)
T = TIP - timedelta(hours=3)
ERA = date(2026, 1, 1)
BEFORE = date(2025, 12, 20)
ON_CUTOFF = date(2026, 1, 1)
NEW_YORK = ZoneInfo("America/New_York")


def _game(
    game_id: int,
    on: date,
    *,
    tip: datetime | None = TIP,
    season: int = 2025,
) -> GameRecord:
    return GameRecord(
        league="nba",
        bdl_game_id=game_id,
        season=season,
        game_date=on,
        datetime_utc=tip,
        season_type="regular_season",
        home_team_id=14,
    )


def _stat(game_id: int, on: date, *, season: int = 2025) -> StatRecord:
    return StatRecord(
        league="nba",
        bdl_game_id=game_id,
        bdl_player_id=237,
        bdl_team_id=14,
        season=season,
        game_date=on,
        dnp=False,
        seconds_played=1800,
        pts=10,
        reb=4,
        ast=5,
        fg3m=1,
        stl=1,
        blk=1,
    )


def _actuals(game_id: int) -> list[ActualRecord]:
    values = {market: 0 for market in CATALOG_MARKETS}
    values["player_points"] = 10
    return [
        ActualRecord("nba", game_id, 237, market, values[market]) for market in CATALOG_MARKETS
    ]


def _odds(
    game_id: int,
    book: str,
    snapshot_at: datetime | None,
    spread: float | None,
    total: float | None,
    *,
    kind: str = "opening",
) -> GameOddsRecord:
    return GameOddsRecord(
        league="nba",
        bdl_game_id=game_id,
        book_key=book,
        snapshot_kind=kind,
        snapshot_at=snapshot_at,
        spread_home_value=spread,
        total_value=total,
    )


def _strict_visible(kind: str, snapshot_at: datetime | None, as_of: datetime | None) -> bool:
    """The rule this change must not widen when the flag is off."""
    if kind != "opening" or snapshot_at is None or as_of is None:
        return False
    return snapshot_at <= as_of


def _canon(rows: list[dict[str, object]]) -> str:
    def _ser(value: object) -> str:
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, date):
            return value.isoformat()
        raise TypeError(type(value).__name__)

    return json.dumps(rows, default=_ser, sort_keys=True, separators=(",", ":"))


def _assembled(
    odds: list[GameOddsRecord],
    *,
    on: date = BEFORE,
    tip: datetime | None = TIP,
    admit: bool = False,
    era: date | None = None,
    source: str = "documented_default",
) -> list[dict[str, object]]:
    dataset = assemble_dataset(
        [_game(1, on, tip=tip)],
        [_stat(1, on)],
        _actuals(1),
        season_start=2025,
        season_end=2025,
        git_head="spo161",
        odds=odds,
        admit_placeholder_openers=admit,
        placeholder_era_before=era,
        placeholder_era_source=source,
    )
    return dataset.rows


def test_flag_off_matches_the_strict_rule_and_the_call_without_the_flag() -> None:
    """Default and explicit flag-off agree with a hand-written ``<= T`` oracle."""
    cases = [
        ("opening", T - timedelta(seconds=1), True),
        ("opening", T, True),
        ("opening", T + timedelta(seconds=1), False),
        ("opening", TIP, False),
        ("opening", TIP + timedelta(microseconds=1), False),
        ("opening", None, False),
        ("closing", T, False),
        ("live", TIP, False),
        ("closing", TIP, False),
    ]
    for kind, stamp, expected in cases:
        assert _strict_visible(kind, stamp, T) is expected
        assert (
            opening_game_odds_visible(snapshot_kind=kind, snapshot_at=stamp, as_of=T) is expected
        )
        assert (
            opening_game_odds_visible(
                snapshot_kind=kind,
                snapshot_at=stamp,
                as_of=T,
                admit_placeholder_openers=False,
                tip=TIP,
                game_date=BEFORE,
                placeholder_era_before=ERA,
            )
            is expected
        )

    books = [
        _odds(1, "draftkings", T, -4, 220),
        _odds(1, "fanduel", TIP, -2, 220),
        _odds(1, "betmgm", TIP + timedelta(seconds=1), -100, 900),
        _odds(1, "caesars", TIP, 50, 400, kind="closing"),
    ]
    plain = opening_odds_features(
        books, league="nba", bdl_game_id=1, is_home=True, as_of=T
    )
    flagged = opening_odds_features(
        books,
        league="nba",
        bdl_game_id=1,
        is_home=True,
        as_of=T,
        admit_placeholder_openers=False,
        tip=TIP,
        game_date=BEFORE,
        placeholder_era_before=ERA,
    )
    assert plain == flagged
    assert plain["opening_books"] == 1
    assert plain["opening_spread_home"] == -4
    assert json.dumps(plain, sort_keys=True) == json.dumps(flagged, sort_keys=True)

    default_rows = assemble_dataset(
        [_game(1, BEFORE)],
        [_stat(1, BEFORE)],
        _actuals(1),
        season_start=2025,
        season_end=2025,
        git_head="spo161",
        odds=books,
    ).rows
    off_rows = _assembled(books, admit=False)
    assert _canon(default_rows) == _canon(off_rows)
    assert off_rows[0]["opening_books"] == 1
    assert off_rows[0]["opening_spread_home"] == -4
    assert off_rows[0]["as_of"] == T


def test_flag_on_admits_only_exact_tip_openers_before_the_cutoff() -> None:
    tip_book = [_odds(1, "draftkings", TIP, -3, 210)]
    admitted = _assembled(tip_book, admit=True, era=ERA, source="caller")
    assert admitted[0]["opening_books"] == 1
    assert admitted[0]["opening_spread_home"] == -3
    assert admitted[0]["opening_total"] == 210
    assert admitted[0]["team_implied_points"] == 106.5
    assert admitted[0]["opp_implied_points"] == 103.5
    assert admitted[0]["as_of"] == T

    late = _assembled([_odds(1, "draftkings", TIP + timedelta(microseconds=1), -3, 210)], admit=True)
    assert late[0]["opening_books"] == 0
    assert late[0]["opening_spread_home"] is None

    early = _assembled([_odds(1, "draftkings", TIP - timedelta(microseconds=1), -3, 210)], admit=True)
    assert early[0]["opening_books"] == 0

    same_instant = datetime(2025, 12, 19, 19, 30, tzinfo=NEW_YORK)
    assert same_instant.astimezone(timezone.utc) == TIP
    zoned = _assembled([_odds(1, "draftkings", same_instant, -3, 210)], admit=True)
    assert zoned[0]["opening_books"] == 1

    on_cutoff = _assembled(
        [_odds(1, "draftkings", TIP, -3, 210)],
        on=ON_CUTOFF,
        admit=True,
    )
    assert on_cutoff[0]["opening_books"] == 0
    later_tip = datetime(2026, 1, 21, 0, 30, tzinfo=UTC)
    after = _assembled(
        [_odds(1, "draftkings", later_tip, -99, 300)],
        on=date(2026, 1, 20),
        tip=later_tip,
        admit=True,
    )
    assert after[0]["opening_books"] == 0
    still_strict = _assembled(
        [_odds(1, "draftkings", later_tip - timedelta(hours=3), -4, 220)],
        on=date(2026, 1, 20),
        tip=later_tip,
        admit=True,
    )
    assert still_strict[0]["opening_books"] == 1
    assert still_strict[0]["opening_spread_home"] == -4

    day_before = date(2025, 12, 31)
    kept = _assembled(
        [_odds(1, "draftkings", datetime(2026, 1, 1, 0, 30, tzinfo=UTC), -3, 210)],
        on=day_before,
        tip=datetime(2026, 1, 1, 0, 30, tzinfo=UTC),
        admit=True,
    )
    assert kept[0]["opening_books"] == 1

    for kind in ("closing", "live"):
        rows = _assembled([_odds(1, "draftkings", TIP, -3, 210, kind=kind)], admit=True)
        assert rows[0]["opening_books"] == 0

    midnight = datetime(2025, 12, 20, 5, 0, tzinfo=UTC)
    null_tip = _assembled(
        [_odds(1, "draftkings", midnight + timedelta(seconds=1), -3, 210)],
        tip=None,
        admit=True,
    )
    assert null_tip[0]["tip_fallback"] is True
    assert null_tip[0]["as_of"] == midnight
    assert null_tip[0]["opening_books"] == 0

    mixed = _assembled(
        [
            _odds(1, "draftkings", T, -4, 220),
            _odds(1, "fanduel", TIP, -2, 220),
        ],
        admit=True,
    )
    assert mixed[0]["opening_books"] == 2
    assert mixed[0]["opening_spread_home"] == -3

    with pytest.raises(ValueError, match="placeholder_era_before is required"):
        opening_game_odds_visible(
            snapshot_kind="opening",
            snapshot_at=TIP,
            as_of=T,
            admit_placeholder_openers=True,
            tip=TIP,
            game_date=BEFORE,
            placeholder_era_before=None,
        )
    with pytest.raises(GameOddsError, match="duplicate opening book"):
        opening_odds_features(
            [_odds(1, "draftkings", TIP, -3, 210), _odds(1, "draftkings", TIP, -1, 200)],
            league="nba",
            bdl_game_id=1,
            is_home=True,
            as_of=T,
            admit_placeholder_openers=True,
            tip=TIP,
            game_date=BEFORE,
            placeholder_era_before=ERA,
        )


def test_prop_odds_are_never_admitted_and_absence_columns_do_not_move() -> None:
    assert (
        placeholder_opener_admitted(
            source="player_prop_snapshots",
            snapshot_kind="opening",
            snapshot_at=TIP,
            tip=TIP,
            game_date=BEFORE,
            era_before=ERA,
        )
        is False
    )
    assert line_visible_at_t(TIP, T) is False
    assert line_visible_at_t(T, T) is True
    with pytest.raises(SourceError, match="player_prop_snapshots"):
        from app.ml.sources import require_feature_source

        require_feature_source("player_prop_snapshots")

    odds = [_odds(1, "draftkings", TIP, -3, 210)]
    off = _assembled(odds, admit=False)[0]
    on = _assembled(odds, admit=True)[0]
    assert off["as_of"] == on["as_of"]
    for name in ABSENCE_FEATURE_COLUMNS:
        assert off[name] == on[name]
    assert off["player_injury_status"] == on["player_injury_status"]


def test_metadata_records_the_flag_and_the_unconfirmed_default() -> None:
    dataset = assemble_dataset(
        [_game(1, BEFORE)],
        [_stat(1, BEFORE)],
        _actuals(1),
        season_start=2025,
        season_end=2025,
        git_head="spo161",
        odds=[_odds(1, "draftkings", TIP, -3, 210)],
        admit_placeholder_openers=True,
    )
    block = dataset.metadata["placeholder_openers"]
    assert isinstance(block, dict)
    assert block["admit"] is True
    assert block["applied"] is True
    assert block["tip_tolerance_seconds"] == 0
    assert block["era_before"] == "2026-01-01"
    assert block["era_rule"] == "games.date strictly before era_before"
    assert block["era_source"] == "documented_default"
    assert block["era_before_needs_confirmation"] is True
    assert "PENDING" in str(block["era_before_evidence"])
    assert "player_prop_snapshots" in str(block["prop_odds"])
    assert "://" not in json.dumps(block)

    off = assemble_dataset(
        [_game(1, BEFORE)],
        [_stat(1, BEFORE)],
        _actuals(1),
        season_start=2025,
        season_end=2025,
        git_head="spo161",
    )
    off_block = off.metadata["placeholder_openers"]
    assert isinstance(off_block, dict)
    assert off_block["admit"] is False
    assert off_block["applied"] is False
    assert DEFAULT_PLACEHOLDER_ERA_BEFORE == date(2026, 1, 1)

    args = build_parser().parse_args(
        ["--dsn-env", "ML_DATABASE_URL", "--seasons", "2024:2025", "--out", "x.parquet"]
    )
    assert args.admit_placeholder_openers is False
    assert args.placeholder_era_before is None
    assert args.hours_before_tip == 3
    chosen = build_parser().parse_args(
        [
            "--dsn-env",
            "ML_DATABASE_URL",
            "--seasons",
            "2024:2025",
            "--out",
            "x.parquet",
            "--admit-placeholder-openers",
            "--placeholder-era-before",
            "2025-06-01",
        ]
    )
    assert chosen.admit_placeholder_openers is True
    assert chosen.placeholder_era_before == date(2025, 6, 1)


def _frames() -> tuple[pd.DataFrame, pd.DataFrame]:
    strict, flag_on = build_pair()
    return pd.DataFrame(strict), pd.DataFrame(flag_on)


def test_ablation_scores_one_row_set_and_excludes_2026() -> None:
    strict, flag_on = _frames()
    first = run_openers(strict, flag_on, [], seed=158, draws=200)
    second = run_openers(strict, flag_on, [], seed=158, draws=200)
    assert first == second
    assert first["recommendation_code"] == "keep_off"
    assert first["reading"] == "no_clean_gain"
    assert first["production_flag_changed"] is False
    assert first["enables_placeholder_openers"] is False
    assert first["admit_placeholder_openers_default"] is False
    assert first["placeholder_era_needs_confirmation"] is True
    assert first["tip_tolerance_seconds"] == 0
    split = first["split"]
    assert split["train_seasons_present"] == [2024]
    assert split["selection_seasons_present"] == [2025]
    assert split["season_2026_27_rows"] == 2
    assert split["season_2026_27_used_for_training_or_selection"] is False
    assert split["train_rows"] == 40
    assert split["validation_rows"] == 36
    assert split["scored_rows"] == 36
    coverage = first["coverage"]
    assert coverage["validation_rows_gaining_a_game_odds_feature"] == 20
    assert coverage["scored_rows_gaining_a_game_odds_feature"] == 20
    assert coverage["validation_rows_with_any_game_odds_value_strict"] == 16
    assert coverage["validation_rows_with_any_game_odds_value_flag_on"] == 36
    points = first["markets"]["player_points"]
    assert points["metric"] == "mae"
    assert points["flag_on"]["mae"] < points["strict"]["mae"]
    assert points["flag_on"]["mae_row_count"] == 36
    assert points["strict"]["mae_row_count"] == 36
    assert points["naive_last10"]["mae_row_count"] == 36
    assert points["flag_on_minus_strict"]["draws"] == 200
    assert points["flag_on_minus_strict"]["seed"] == 158
    assert points["flag_on_minus_strict"]["cluster"] == "game date"
    assert points["flag_on_minus_strict"]["cluster_count"] == 18
    assert points["flag_on_minus_strict"]["point"] < 0
    assert points["flag_on_minus_strict"]["ci_low"] <= points["flag_on_minus_strict"]["point"]
    assert points["flag_on_minus_strict"]["point"] <= points["flag_on_minus_strict"]["ci_high"]
    doubles = first["markets"]["player_double_double"]
    assert doubles["metric"] == "brier"
    assert doubles["flag_on"]["brier_row_count"] == 36
    other = run_openers(strict, flag_on, [], seed=159, draws=200)
    other_points = other["markets"]["player_points"]["flag_on_minus_strict"]
    assert {key: value for key, value in other_points.items() if key != "seed"} != {
        key: value for key, value in points["flag_on_minus_strict"].items() if key != "seed"
    }


def test_bootstrap_is_deterministic_and_clusters_by_date() -> None:
    dates = ["2025-01-01", "2025-01-01", "2025-01-01", "2025-01-02"]
    left = np.array([0.0, 0.0, 0.0, 9.0])
    right = np.array([1.0, 1.0, 1.0, 0.0])
    first = date_cluster_bootstrap_delta(dates, left, right, draws=40, seed=158)
    second = date_cluster_bootstrap_delta(dates, left, right, draws=40, seed=158)
    assert first == second
    assert first["cluster_count"] == 2
    assert first["row_count"] == 4
    assert first["point"] == 1.5
    varied_dates = [f"2025-02-{day:02d}" for day in range(1, 9) for _ in range(2)]
    varied_left = np.array([index * 0.37 for index in range(16)])
    varied_right = np.array([((index * 3) % 7) * 0.2 for index in range(16)])
    seeded = date_cluster_bootstrap_delta(varied_dates, varied_left, varied_right, draws=80, seed=158)
    other = date_cluster_bootstrap_delta(varied_dates, varied_left, varied_right, draws=80, seed=159)
    assert seeded["cluster_count"] == 8
    assert seeded["row_count"] == 16
    assert {key: value for key, value in other.items() if key != "seed"} != {
        key: value for key, value in seeded.items() if key != "seed"
    }
    one = date_cluster_bootstrap_delta(
        ["2025-01-01", "2025-01-01"],
        np.array([1.0, 3.0]),
        np.array([0.0, 0.0]),
        draws=25,
        seed=1,
    )
    assert one["cluster_count"] == 1
    assert one["ci_low"] == one["ci_high"] == one["point"] == 2.0
    with pytest.raises(OpenerAblationError, match="finite"):
        date_cluster_bootstrap_delta(["2025-01-01"], np.array([np.nan]), np.array([0.0]), draws=5, seed=1)


def test_ablation_errors_are_not_keyerror() -> None:
    strict, flag_on = _frames()
    only_2026 = strict.loc[strict["season"] == 2026].reset_index(drop=True)
    with pytest.raises(OpenerAblationError, match="2026"):
        run_openers(only_2026, only_2026.copy(), [], draws=5)
    broken = flag_on.copy()
    broken.loc[0, "bdl_game_id"] = 999999
    with pytest.raises(OpenerAblationError, match="different row sets"):
        run_openers(strict, broken, [], draws=5)
    missing = strict.drop(columns=["date"])
    with pytest.raises(OpenerAblationError, match="date"):
        run_openers(missing, missing.copy(), [], draws=5)
    no_odds = strict.drop(columns=["opening_spread_home"])
    with pytest.raises(OpenerAblationError, match="opening_spread_home"):
        rows_gaining_game_odds_feature(no_odds, no_odds.copy())


def test_cli_writes_aggregate_json_without_player_rows(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    strict, flag_on = build_pair()
    strict_path = tmp_path / "strict.json"
    flag_path = tmp_path / "flag_on.json"
    strict_path.write_text(json.dumps(strict), encoding="utf-8")
    flag_path.write_text(json.dumps(flag_on), encoding="utf-8")
    out = tmp_path / "ablation.json"
    report = tmp_path / "ablation.md"
    code = main(
        [
            "--strict-dataset",
            str(strict_path),
            "--flag-on-dataset",
            str(flag_path),
            "--out",
            str(out),
            "--report",
            str(report),
            "--bootstrap-draws",
            "80",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    payload = json.loads(out.read_text(encoding="utf-8"))
    text = out.read_text(encoding="utf-8") + report.read_text(encoding="utf-8")
    assert payload["bootstrap_draws"] == 80
    assert payload["split"]["season_2026_27_used_for_training_or_selection"] is False
    report_text = report.read_text(encoding="utf-8")
    assert "flag_on player_points MAE" in report_text
    assert "BRIER" in report_text
    assert str(PLAYER) not in text
    assert "1611000" not in text
    assert "1612000" not in text
    assert "bdl_player_id" not in text
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([{key: value for key, value in strict[0].items() if key != "date"}]), encoding="utf-8")
    failed = main(
        [
            "--strict-dataset",
            str(bad),
            "--flag-on-dataset",
            str(bad),
            "--out",
            str(tmp_path / "no.json"),
        ]
    )
    err = capsys.readouterr().err
    assert failed == 1
    assert "KeyError" not in err
    assert "Traceback" not in err
    assert "date" in err
