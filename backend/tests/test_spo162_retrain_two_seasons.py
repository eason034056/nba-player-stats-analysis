"""SPO-162 two-season retrain. Fixtures are synthetic and hand-checkable."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from app.ml.baseline import BINARY_MARKETS, SUM_MARKETS, headline_feature_names
from app.ml.build_dataset import (
    OUTPUT_COLUMNS,
    DatasetError,
    assemble_dataset,
    build_parser,
    frame_from_rows,
    output_columns,
)
from app.ml.labels import CATALOG_MARKETS
from app.ml.load import READ_QUERIES, ActualRecord, GameOddsRecord, GameRecord, StatRecord
from app.ml.prop_lines import (
    PROP_SNAPSHOT_SQL,
    PropLineError,
    PropSnapshot,
    load_prop_line_snapshots,
    median_prop_line_at_t,
    prop_line_column_names,
    snapshot_visible_at_t,
)
from app.ml.retrain_two_seasons import (
    MIN_VALIDATION_DATES,
    RetrainError,
    arm_specs,
    as_date,
    assert_time_ordered,
    box_score_feature_names,
    choose_baseline,
    date_in_windows,
    fit_arm_models,
    main,
    odds_feature_names,
    parse_real_opener_windows,
    prop_coverage_note,
    real_opener_mask,
    run_retrain,
    shared_ready_mask,
    split_two_seasons,
)
from app.ml.sources import SourceError, require_feature_source
from app.ml.train_baseline import fit_baseline
from tests.spo162_rows import (
    CUTOFF,
    catalog_is_complete,
    expected_points_mae,
    expected_triple_double_rate,
    exclude_rows,
    injury_rows,
    placeholder_rows,
    strict_rows,
    write_fixtures,
)

TIP = datetime(2025, 12, 20, 0, 30, tzinfo=UTC)
T = TIP - timedelta(hours=3)
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "spo162"


def _frame(rows: list[dict[str, object]]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def _prop(
    book: str,
    stamp: datetime | None,
    line: float,
    *,
    kind: str = "opening",
    market: str = "player_points",
    game_id: int = 1,
    player_id: int = 237,
) -> PropSnapshot:
    return PropSnapshot(
        league="nba",
        bdl_game_id=game_id,
        bdl_player_id=player_id,
        book_key=book,
        market=market,
        snapshot_kind=kind,
        snapshot_at=stamp,
        line=line,
    )


def _game(game_id: int = 1) -> GameRecord:
    return GameRecord(
        league="nba",
        bdl_game_id=game_id,
        season=2025,
        game_date=date(2025, 12, 20),
        datetime_utc=TIP,
        season_type="regular_season",
        home_team_id=14,
    )


def _stat(game_id: int = 1) -> StatRecord:
    return StatRecord(
        league="nba",
        bdl_game_id=game_id,
        bdl_player_id=237,
        bdl_team_id=14,
        season=2025,
        game_date=date(2025, 12, 20),
        dnp=False,
        seconds_played=1800,
        pts=10,
        reb=4,
        ast=5,
        fg3m=1,
        stl=1,
        blk=1,
    )


def _actuals(game_id: int = 1) -> list[ActualRecord]:
    values = {market: 0 for market in CATALOG_MARKETS}
    values["player_points"] = 10
    return [ActualRecord("nba", game_id, 237, market, values[market]) for market in CATALOG_MARKETS]


def _intervals(low: float, high: float) -> dict[str, dict[str, float]]:
    return {"ci_low": low, "ci_high": high, "point": (low + high) / 2}


def _arm_markets(
    default: dict[str, dict[str, float]],
    overrides: dict[str, dict[str, dict[str, float]]] | None = None,
) -> dict[str, dict[str, dict[str, float]]]:
    overrides = overrides or {}
    block: dict[str, dict[str, dict[str, float]]] = {}
    for market in list(SUM_MARKETS) + list(BINARY_MARKETS):
        refs = {name: dict(value) for name, value in default.items()}
        for name, value in overrides.get(market, {}).items():
            refs[name] = dict(value)
        block[market] = refs
    return block


def _win() -> dict[str, float]:
    return _intervals(-1.0, -0.1)


def _tie() -> dict[str, float]:
    return _intervals(-0.2, 0.2)


def _loss() -> dict[str, float]:
    return _intervals(0.1, 1.0)


def test_catalog_fixture_covers_every_market() -> None:
    assert catalog_is_complete()


def test_prop_line_matches_the_game_odds_clock() -> None:
    """Exactly T is in by default. After T is always out. Exclusion drops exact T."""
    after = T + timedelta(microseconds=1)
    before = T - timedelta(microseconds=1)
    assert snapshot_visible_at_t(T, T) is True
    assert snapshot_visible_at_t(T, T, exclude_exact_t=True) is False
    assert snapshot_visible_at_t(before, T) is True
    assert snapshot_visible_at_t(before, T, exclude_exact_t=True) is True
    assert snapshot_visible_at_t(after, T) is False
    assert snapshot_visible_at_t(after, T, exclude_exact_t=True) is False
    assert snapshot_visible_at_t(TIP, T) is False
    assert snapshot_visible_at_t(TIP, T, exclude_exact_t=True) is False
    assert snapshot_visible_at_t(None, T) is False
    rows = [
        _prop("draftkings", T - timedelta(hours=1), 10),
        _prop("draftkings", T, 99),
        _prop("fanduel", before, 12),
        _prop("fanduel", TIP, 50),
    ]
    kept = dict(league="nba", bdl_game_id=1, bdl_player_id=237, market="player_points", as_of=T)
    assert median_prop_line_at_t(rows, **kept) == 55.5
    assert median_prop_line_at_t(rows, exclude_exact_t=True, **kept) == 11


def test_assemble_drops_tip_stamped_props_even_when_the_placeholder_flag_is_on() -> None:
    """The game-odds flag can keep a tip opener. It cannot keep a tip prop."""
    props = [
        _prop("draftkings", T - timedelta(hours=1), 10),
        _prop("draftkings", T, 99),
        _prop("fanduel", T - timedelta(seconds=1), 12),
        _prop("fanduel", TIP, 50),
    ]
    odds = [
        GameOddsRecord(
            league="nba",
            bdl_game_id=1,
            book_key="draftkings",
            snapshot_kind="opening",
            snapshot_at=TIP,
            spread_home_value=-3,
            total_value=210,
        )
    ]
    flagged = assemble_dataset(
        [_game()],
        [_stat()],
        _actuals(),
        season_start=2025,
        season_end=2025,
        git_head="spo162",
        odds=odds,
        admit_placeholder_openers=True,
        placeholder_era_before=date(2026, 1, 1),
        placeholder_era_source="caller",
        include_prop_lines=True,
        prop_snapshots=props,
    )
    row = flagged.rows[0]
    assert row["opening_books"] == 1
    assert row["opening_spread_home"] == -3
    assert row["prop_line_player_points"] == 55.5
    assert row["prop_line_player_rebounds"] is None
    dropped = assemble_dataset(
        [_game()],
        [_stat()],
        _actuals(),
        season_start=2025,
        season_end=2025,
        git_head="spo162",
        odds=odds,
        admit_placeholder_openers=True,
        placeholder_era_before=date(2026, 1, 1),
        placeholder_era_source="caller",
        include_prop_lines=True,
        exclude_props_at_t=True,
        prop_snapshots=props,
    )
    assert dropped.rows[0]["opening_books"] == 1
    assert dropped.rows[0]["prop_line_player_points"] == 11
    tip_only = assemble_dataset(
        [_game()],
        [_stat()],
        _actuals(),
        season_start=2025,
        season_end=2025,
        git_head="spo162",
        odds=odds,
        admit_placeholder_openers=True,
        placeholder_era_before=date(2026, 1, 1),
        placeholder_era_source="caller",
        include_prop_lines=True,
        prop_snapshots=[_prop("draftkings", TIP, 50)],
    )
    assert tip_only.rows[0]["prop_line_player_points"] is None
    with pytest.raises(DatasetError, match="include_prop_lines"):
        assemble_dataset(
            [_game()],
            [_stat()],
            _actuals(),
            season_start=2025,
            season_end=2025,
            git_head="spo162",
            include_prop_lines=False,
            exclude_props_at_t=True,
        )
    assert set(row) == set(output_columns(True))
    frame = frame_from_rows(flagged.rows)
    assert list(frame.columns) == list(output_columns(True))

    silent = assemble_dataset(
        [_game()],
        [_stat()],
        _actuals(),
        season_start=2025,
        season_end=2025,
        git_head="spo162",
        odds=odds,
        admit_placeholder_openers=True,
        placeholder_era_before=date(2026, 1, 1),
        placeholder_era_source="caller",
        include_prop_lines=False,
        prop_snapshots=props,
    )
    assert set(silent.rows[0]) == set(OUTPUT_COLUMNS)
    assert "prop_line_player_points" not in silent.rows[0]
    assert silent.metadata["include_prop_lines"] is False
    assert silent.metadata["prop_line_features"] == []
    default_frame = frame_from_rows(silent.rows)
    assert list(default_frame.columns) == list(OUTPUT_COLUMNS)


def test_default_parser_leaves_prop_lines_off_and_the_allow_list_rejects_them() -> None:
    args = build_parser().parse_args(
        ["--dsn-env", "ML_DATABASE_URL", "--seasons", "2024:2025", "--out", "x.parquet"]
    )
    assert args.include_prop_lines is False
    assert args.exclude_props_at_t is False
    with pytest.raises(SourceError, match="player_prop_snapshots"):
        require_feature_source("player_prop_snapshots")
    for sql in READ_QUERIES:
        assert "player_prop_snapshots" not in sql.lower()
    folded = " ".join(PROP_SNAPSHOT_SQL.lower().split())
    assert folded.startswith("select")
    assert "player_prop_snapshots" in folded
    assert "snapshot_at is not null" in folded
    assert "interval" not in folded
    with pytest.raises(PropLineError, match="include_prop_lines"):
        asyncio.run(
            load_prop_line_snapshots(
                None,
                league="nba",
                seasons=range(2024, 2026),
                include_prop_lines=False,
            )
        )


def test_split_never_leaks_and_2026_raises() -> None:
    frame = _frame(strict_rows())
    split = split_two_seasons(frame, date.fromisoformat(CUTOFF))
    train_dates = [as_date(value) for value in split.train["date"]]
    valid_dates = [as_date(value) for value in split.validation["date"]]
    assert max(train_dates) < min(valid_dates)
    assert date(2026, 1, 15) in train_dates
    assert date(2026, 1, 15) not in valid_dates
    assert date(2026, 1, 16) in valid_dates
    assert set(split.train["season"].tolist()) == {2024, 2025}
    assert set(split.validation["season"].tolist()) == {2025}
    assert 2023 in set(split.ignored_other["season"].tolist())
    assert "playoffs" in set(split.excluded_not_regular["season_type"].tolist())
    ready = shared_ready_mask(split.validation)
    assert int(ready.sum()) == 4
    dropped = split.validation.loc[~ready, "bdl_game_id"].tolist()
    assert dropped == [2511]
    future = _frame(strict_rows())
    future.loc[future.index[0], "season"] = 2026
    with pytest.raises(RetrainError, match="2026"):
        split_two_seasons(future, date.fromisoformat(CUTOFF))
    with pytest.raises(RetrainError, match="2024-25"):
        split_two_seasons(frame, date(2024, 11, 15))
    with pytest.raises(RetrainError, match="empty"):
        split_two_seasons(frame, date(2026, 6, 1))
    with pytest.raises(RetrainError, match="strictly before"):
        assert_time_ordered([date(2026, 1, 15)], [date(2026, 1, 15)])


def test_hand_metrics_match_the_training_mean() -> None:
    """Six training rows do not split. Points MAE is |10-20| and |30-20| twice, over 4 rows."""
    payload = run_retrain(
        _frame(strict_rows()),
        _frame(placeholder_rows()),
        _frame(exclude_rows()),
        cutoff=date.fromisoformat(CUTOFF),
        seed=162,
        draws=40,
        command="python -m app.ml.retrain_two_seasons --dataset fixture",
        code_version="test",
    )
    assert payload["recommendation_code"] == "keep_box_score"
    assert payload["ran_against_database"] is False
    assert payload["real_database_metrics"] == "PENDING"
    assert payload["seed"] == 162
    split = payload["split"]
    assert split["train_rows"] == 6
    assert split["validation_rows"] == 5
    assert split["scored_rows"] == 4
    assert split["max_train_date"] < split["min_validation_date"]
    assert split["season_2026_27_used_for_training_or_selection"] is False
    assert split["validation_game_dates"] == 2
    points = payload["markets"]["player_points"]
    mae = expected_points_mae()
    assert mae == 10
    for arm_name in (
        "box_score",
        "injury",
        "odds",
        "both",
        "both_placeholder",
        "both_exclude_exact_t",
        "naive_last10",
    ):
        block = points[arm_name]
        assert block["mae"] == pytest.approx(mae)
        assert block["mae_row_count"] == 4
        assert block["rows_scored"] == 4
        if arm_name != "naive_last10":
            assert block["pinball"] == pytest.approx(mae / 2)
            assert points[f"{arm_name}_minus_naive"]["point"] == pytest.approx(0)
            assert points[f"{arm_name}_minus_naive"]["ci_low"] == pytest.approx(0)
            assert points[f"{arm_name}_minus_naive"]["ci_high"] == pytest.approx(0)
    rebounds = payload["markets"]["player_rebounds"]["box_score"]
    assert rebounds["mae"] == pytest.approx(0)
    assert rebounds["pinball"] == pytest.approx(0)
    double = payload["markets"]["player_double_double"]["box_score"]
    assert double["brier"] == pytest.approx(0.25)
    triple = payload["markets"]["player_triple_double"]["box_score"]
    rate = expected_triple_double_rate()
    assert rate == pytest.approx(1 / 6)
    assert triple["brier"] == pytest.approx(rate ** 2)
    box = payload["arms"]["box_score"]
    assert box["trainer"] == "fit_arm"
    assert "opening_spread_home" not in box["feature_columns"]
    assert "prop_line_player_points" not in box["feature_columns"]
    assert "team_missing_minutes" not in box["feature_columns"]
    odds = payload["arms"]["odds"]
    assert "prop_line_player_points" in odds["features_actually_fit"]
    assert "prop_line_player_rebounds" in odds["features_dropped_all_missing_in_train"]
    assert "opening_spread_home" in odds["features_dropped_all_missing_in_train"]
    assert "team_missing_minutes" in payload["arms"]["injury"]["features_actually_fit"]
    assert "opening_spread_home" in payload["arms"]["both_placeholder"]["features_actually_fit"]
    coverage = payload["coverage"]
    assert coverage["scored_strict"]["game_odds_share"] == 0
    assert coverage["scored_placeholder"]["game_odds_share"] == 1
    assert coverage["scored_strict"]["injury_share"] == pytest.approx(0.5)
    assert coverage["scored_strict"]["prop_line_share"] == 1
    assert coverage["scored_exclude_exact_t"]["prop_line_share"] == 0
    assert coverage["by_season"]["strict"]["2024"]["injury_share"] == 1
    assert coverage["by_season"]["strict"]["2024"]["prop_line_share"] == 1
    assert coverage["by_season"]["exclude_exact_t"]["2024"]["prop_line_share"] == 0
    assert coverage["by_season"]["strict"]["2025"]["prop_line_share"] == 1
    assert coverage["by_season"]["exclude_exact_t"]["2025"]["prop_line_share"] == 0
    assert coverage["by_season"]["strict"]["2025"]["game_odds_share"] == 0
    assert coverage["by_season"]["placeholder"]["2025"]["game_odds_share"] == 1
    note = payload["prop_lines"]
    assert note["tip_admission_worth_a_ticket"] is False
    assert note["exact_t_is_load_bearing"] is True
    assert "prop_line_player_points" not in payload["arms"]["both_exclude_exact_t"]["features_actually_fit"]
    assert payload["decision"]["exclude_exact_t_needs_ticket"] is False
    assert payload["decision"]["exclude_props_at_t_stays_off"] is True
    assert payload["decision"]["placeholder_flag_stays_off"] is True
    assert payload["decision"]["production_flags_changed"] is False
    assert payload["decision"]["props_measurable"] is False
    assert payload["decision"]["prop_evidence"] == "not_measurable"
    assert "not measurable" in str(payload["recommendation"])
    subset = payload["real_opener_subset"]
    assert subset["rows"] == 2
    assert subset["game_dates"] == 1
    assert subset["status"] == "scored"
    assert subset["windows"] == [
        {"start": "2026-01-27", "end": "2026-03-22", "inclusive": True}
    ]
    subset_points = subset["markets"]["player_points"]["box_score"]
    assert subset_points["mae"] == pytest.approx(mae)
    assert subset_points["pinball"] == pytest.approx(mae / 2)
    assert subset_points["rows_scored"] == 2
    season_window = subset["prop_line_coverage"]["season_2025_regular_pregame"]
    assert season_window["inside"]["rows"] == 3
    assert season_window["outside"]["rows"] == 4
    assert season_window["inside"]["prop_line_share"] == 1
    assert season_window["outside"]["prop_line_share"] == 1
    text = json.dumps(payload)
    assert "bdl_player_id" not in text
    assert "postgresql://" not in text


def test_null_prop_columns_reuse_fit_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"baseline": 0, "arm": 0}
    real_arm = fit_arm_models.__globals__["fit_arm"]

    def _baseline(train: pd.DataFrame, seed: int):
        calls["baseline"] += 1
        return fit_baseline(train, seed)

    def _arm(train: pd.DataFrame, names: object, seed: int):
        calls["arm"] += 1
        return real_arm(train, names, seed)

    monkeypatch.setattr("app.ml.retrain_two_seasons.fit_baseline", _baseline)
    monkeypatch.setattr("app.ml.retrain_two_seasons.fit_arm", _arm)
    split = split_two_seasons(_frame(strict_rows()), date.fromisoformat(CUTOFF))
    train = split.train.copy()
    for name in prop_line_column_names():
        train[name] = None
    _fitted, trainer = fit_arm_models(train, odds_feature_names(), 162)
    assert trainer == "fit_baseline"
    assert calls["baseline"] == 1
    assert calls["arm"] == 0
    calls["baseline"] = 0
    _fitted, trainer = fit_arm_models(train, box_score_feature_names(), 162)
    assert trainer == "fit_arm"
    assert calls["baseline"] == 0
    assert calls["arm"] == 1
    assert tuple(box_score_feature_names()) != tuple(headline_feature_names())


def test_choose_baseline_follows_the_prewritten_rule() -> None:
    win = _win()
    tie = _tie()
    loss = _loss()
    base = {"versus_naive": tie, "versus_box_score": tie, "versus_injury": tie, "versus_odds": tie, "versus_both": tie}
    eligible = {
        name: True
        for name in (
            "box_score",
            "injury",
            "odds",
            "both",
            "both_placeholder",
            "both_exclude_exact_t",
        )
    }

    def _decide(cluster: int, **arms: dict[str, dict[str, float]]) -> dict[str, object]:
        comparisons = {name: _arm_markets(refs) for name, refs in arms.items()}
        return choose_baseline(
            comparisons,
            eligible=eligible,
            ineligible_reason={},
            cluster_count=cluster,
        )

    injury_only = _decide(
        20,
        injury={**base, "versus_naive": win, "versus_box_score": win},
        odds=base,
        both=base,
        both_placeholder=base,
        box_score=base,
    )
    assert injury_only["code"] == "baseline_injury"
    assert injury_only["selected_arm"] == "injury"

    touch = dict(base)
    touch["versus_naive"] = _intervals(-1.0, 0.0)
    touch["versus_box_score"] = win
    tied = _decide(20, injury=touch, odds=base, both=base, both_placeholder=base, box_score=base)
    assert tied["code"] == "keep_box_score"

    dust = dict(base)
    dust["versus_naive"] = _intervals(-1e-12, -1e-12)
    dust["versus_box_score"] = win
    dusty = _decide(20, injury=dust, odds=base, both=base, both_placeholder=base, box_score=base)
    assert dusty["code"] == "keep_box_score"

    both_wins = _decide(
        20,
        injury={**base, "versus_naive": win, "versus_box_score": win},
        odds=base,
        both={**base, "versus_naive": win, "versus_box_score": win, "versus_injury": win},
        both_placeholder=base,
        box_score=base,
    )
    assert both_wins["code"] == "baseline_both"

    both_ties_injury = _decide(
        20,
        injury={**base, "versus_naive": win, "versus_box_score": win},
        odds=base,
        both={**base, "versus_naive": win, "versus_box_score": win, "versus_injury": tie},
        both_placeholder=base,
        box_score=base,
    )
    assert both_ties_injury["code"] == "baseline_injury"

    thin = _decide(
        2,
        injury={**base, "versus_naive": win, "versus_box_score": win},
        odds=base,
        both=base,
        both_placeholder=base,
        box_score=base,
    )
    assert thin["code"] == "keep_box_score"
    assert thin["would_have_selected"] == "injury"
    assert thin["validation_dates"] < MIN_VALIDATION_DATES

    veto = _arm_markets(
        {**base, "versus_naive": win, "versus_box_score": win},
        {"player_double_double": {"versus_naive": loss}},
    )
    vetoed = choose_baseline(
        {
            "injury": veto,
            "odds": _arm_markets(base),
            "both": _arm_markets(base),
            "both_placeholder": _arm_markets(base),
            "box_score": _arm_markets(base),
        },
        eligible=eligible,
        ineligible_reason={},
        cluster_count=20,
    )
    assert vetoed["code"] == "keep_box_score"

    gained = _decide(
        20,
        injury=base,
        odds=base,
        both=base,
        both_placeholder={**base, "versus_both": win},
        box_score=base,
    )
    assert gained["code"] == "keep_box_score"
    assert gained["placeholder_gain_needs_ticket"] is True
    assert gained["selected_arm"] == "box_score"

    dropped_t = _decide(
        20,
        injury=base,
        odds=base,
        both=base,
        both_placeholder=base,
        both_exclude_exact_t={**base, "versus_both": win},
        box_score=base,
    )
    assert dropped_t["code"] == "keep_box_score"
    assert dropped_t["exclude_exact_t_needs_ticket"] is True
    assert dropped_t["selected_arm"] == "box_score"
    assert dropped_t["exclude_props_at_t_stays_off"] is True

    full_odds = _arm_markets({**base, "versus_naive": win, "versus_box_score": win})
    hidden = choose_baseline(
        {
            "injury": _arm_markets(base),
            "odds": full_odds,
            "both": _arm_markets(base),
            "both_placeholder": _arm_markets({**base, "versus_both": win}),
            "box_score": _arm_markets(base),
        },
        eligible=eligible,
        ineligible_reason={},
        cluster_count=20,
        subset_comparisons={
            "odds": _arm_markets(base),
            "both": _arm_markets(base),
            "both_placeholder": _arm_markets({**base, "versus_both": win}),
        },
        subset_dates=2,
    )
    assert hidden["code"] == "keep_box_score"
    assert hidden["props_measurable"] is False
    assert hidden["prop_evidence"] == "not_measurable"
    assert "not measurable" in str(hidden["text"])
    assert hidden["placeholder_gain_needs_ticket"] is False
    assert "odds" not in hidden["candidates"]

    primary = choose_baseline(
        {
            "injury": _arm_markets(base),
            "odds": _arm_markets(base),
            "both": _arm_markets(base),
            "box_score": _arm_markets(base),
        },
        eligible=eligible,
        ineligible_reason={},
        cluster_count=20,
        subset_comparisons={"odds": full_odds, "both": _arm_markets(base)},
        subset_dates=20,
    )
    assert primary["code"] == "baseline_odds"
    assert primary["prop_evidence"] == "real_opener_subset"


def test_real_opener_window_rejects_a_reversed_range() -> None:
    windows = parse_real_opener_windows("2026-01-27:2026-03-22")
    assert date_in_windows(date(2026, 1, 27), windows) is True
    assert date_in_windows(date(2026, 3, 22), windows) is True
    assert date_in_windows(date(2026, 1, 26), windows) is False
    assert date_in_windows(date(2026, 3, 23), windows) is False
    with pytest.raises(RetrainError, match="ends before"):
        parse_real_opener_windows("2026-03-22:2026-01-27")


def test_real_opener_subset_stays_inside_the_shared_mask() -> None:
    split = split_two_seasons(_frame(strict_rows()), date.fromisoformat(CUTOFF))
    shared = shared_ready_mask(split.validation)
    windows = parse_real_opener_windows("2026-01-27:2026-03-22")
    window = real_opener_mask(split.validation, windows)
    subset = shared & window
    assert int(subset.sum()) < int(shared.sum())
    assert int((subset & ~shared).sum()) == 0
    just_outside = split.validation["date"].astype(str) == "2026-01-16"
    assert bool(just_outside.any())
    assert int((subset & just_outside).sum()) == 0
    unready = split.validation["bdl_game_id"] == 2511
    assert bool(window.loc[unready].all())
    assert int(subset.loc[unready].sum()) == 0


def test_prop_coverage_note_does_not_ask_for_a_tip_flag() -> None:
    load_bearing = prop_coverage_note(1.0, 0.19)
    assert load_bearing["tip_admission_worth_a_ticket"] is False
    assert load_bearing["exact_t_is_load_bearing"] is True
    steady = prop_coverage_note(0.5, 0.4)
    assert steady["exact_t_is_load_bearing"] is False
    assert prop_coverage_note(None, 0.0)["exact_t_is_load_bearing"] is None


def test_cli_writes_aggregate_files(tmp_path: Path) -> None:
    directory = write_fixtures(tmp_path / "fixtures")
    out = tmp_path / "metrics.json"
    report = tmp_path / "report.md"
    code = main(
        [
            "--dataset",
            str(directory / "strict.json"),
            "--dataset-placeholder",
            str(directory / "placeholder.json"),
            "--dataset-exclude-props-at-t",
            str(directory / "exclude.json"),
            "--dataset-injury",
            str(directory / "injury.json"),
            "--cutoff",
            CUTOFF,
            "--out",
            str(out),
            "--report",
            str(report),
            "--bootstrap-draws",
            "20",
            "--code-version",
            "test",
            "--seed",
            "162",
        ]
    )
    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["code_version"] == "test"
    assert payload["inputs"]["dataset"].endswith("strict.json")
    assert payload["inputs"]["dataset_injury"].endswith("injury.json")
    assert "postgresql://" not in out.read_text(encoding="utf-8")
    assert "bdl_player_id" not in report.read_text(encoding="utf-8")
    assert payload["coverage"]["scored_strict"]["injury_share"] == 1
    assert payload["recommendation_code"] == "keep_box_score"
    assert payload["split"]["scored_rows"] == 4
    assert "PENDING" in report.read_text(encoding="utf-8")
    specs = arm_specs()
    assert [arm.name for arm in specs] == [
        "box_score",
        "injury",
        "odds",
        "both",
        "both_placeholder",
        "both_exclude_exact_t",
    ]


def test_checked_in_fixtures_match_the_builder() -> None:
    assert json.loads((FIXTURE_DIR / "strict.json").read_text(encoding="utf-8")) == strict_rows()
    assert json.loads((FIXTURE_DIR / "placeholder.json").read_text(encoding="utf-8")) == placeholder_rows()
    assert json.loads((FIXTURE_DIR / "exclude.json").read_text(encoding="utf-8")) == exclude_rows()
    assert json.loads((FIXTURE_DIR / "injury.json").read_text(encoding="utf-8")) == injury_rows()
