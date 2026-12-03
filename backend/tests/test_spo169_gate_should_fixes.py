"""Behavior checks for the SPO-169 should-fixes. No network. No invented odds."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.models.schemas import EventReadsResponse
from app.services import model_eligibility as eligibility
from app.services.daily_analysis import DailyAnalysisService, best_top_reads
from app.services.event_reads import get_event_reads
from app.services.model_eligibility import (
    ELIGIBLE_REASON,
    NO_RECORDED_EDGE,
    RECORD_UNREADABLE,
    _LOAD_CACHE_MAX,
    _candidate_record_paths,
    is_model_eligible,
)
from app.services.pick_signals import build_nba_signals
from tests.fixtures.odds_api import RECORDED_PLAYER_POINTS, load_odds_fixture
from tests.test_spo165_model_gate import (
    _LINE,
    _PLAYER,
    _PROJECTION,
    _books,
    _closed_entry,
    _open_entry,
    _points_pick,
    _read,
    _write_record,
)


@pytest.fixture(autouse=True)
def _clear_eligibility_cache():
    eligibility._LOAD_CACHE.clear()
    yield
    eligibility._LOAD_CACHE.clear()


def _daily_payload(pick) -> dict:
    return {
        "date": "2026-03-30",
        "analyzed_at": "2026-03-30T00:00:00+00:00",
        "total_picks": 1,
        "picks": [pick.model_dump(mode="json")],
        "stats": None,
        "message": None,
    }


def test_closing_the_file_hides_the_next_cached_daily_number(tmp_path, monkeypatch):
    """A number cached while the market was open is gone on the next read."""
    path = _write_record(tmp_path / "live.json", _open_entry(), _closed_entry())
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))
    pick = _points_pick(_PROJECTION)
    assert pick.projected_value is not None
    open_blend = pick.combined_probability
    payload = _daily_payload(pick)

    async def fake_get(_key):
        return payload

    monkeypatch.setattr("app.services.daily_analysis.cache_service.get", fake_get)
    _write_record(path, _closed_entry(), _closed_entry())
    result = asyncio.run(
        DailyAnalysisService().run_daily_analysis(
            date="2026-03-30",
            use_cache=True,
            tz_offset_minutes=0,
            league="nba",
        )
    )
    served = result.picks[0]
    assert served.projected_value is None
    assert served.edge is None
    assert served.projected_minutes is None
    assert served.has_projection is False
    assert served.model_gate == NO_RECORDED_EDGE
    assert served.combined_probability != open_blend
    assert "projection" not in {signal.key for signal in served.signals or []}


def test_closing_the_file_hides_the_next_cached_event_blend(tmp_path, monkeypatch):
    """A blend cached while the market was open changes on the next read."""
    path = _write_record(tmp_path / "live.json", _open_entry(), _closed_entry())
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))
    opened = _read(30.0, league="nba")
    assert opened.model_gate == ELIGIBLE_REASON
    assert "projection" in {signal.key for signal in opened.signals or []}
    cached = EventReadsResponse(
        event_id="evt",
        market="player_points",
        source="snapshot",
        reads=[opened],
    ).model_dump(mode="json")

    async def fake_get(_key):
        return cached

    monkeypatch.setattr("app.services.event_reads.cache_service.get", fake_get)
    _write_record(path, _closed_entry(), _closed_entry())
    result = asyncio.run(get_event_reads("evt", market="player_points", league="nba"))
    served = result.reads[0]
    assert served.model_gate == NO_RECORDED_EDGE
    assert served.combined_probability != opened.combined_probability
    assert "projection" not in {signal.key for signal in served.signals or []}
    assert "30" not in json.dumps(served.model_dump(mode="json"))


def test_closing_the_file_keeps_a_daily_blend_that_never_used_a_projection(
    tmp_path, monkeypatch
):
    """A cached eligible pick with no model number keeps its blend and tier."""
    path = _write_record(tmp_path / "live.json", _open_entry(), _closed_entry())
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))
    pick = _points_pick(None).model_copy(
        update={"combined_probability": 0.72, "tier": "Strong play"}
    )
    assert pick.model_gate == ELIGIBLE_REASON
    assert pick.projected_value is None
    assert pick.has_projection is False
    assert "projection" not in {signal.key for signal in pick.signals or []}

    async def fake_get(_key):
        return _daily_payload(pick)

    monkeypatch.setattr("app.services.daily_analysis.cache_service.get", fake_get)
    _write_record(path, _closed_entry(), _closed_entry())
    result = asyncio.run(
        DailyAnalysisService().run_daily_analysis(
            date="2026-03-30",
            use_cache=True,
            tz_offset_minutes=0,
            league="nba",
        )
    )
    served = result.picks[0]
    assert served.model_gate == NO_RECORDED_EDGE
    assert served.projected_value is None
    assert served.combined_probability == pytest.approx(0.72)
    assert served.tier == "Strong play"


def test_closing_the_file_keeps_an_event_blend_that_never_used_a_projection(
    tmp_path, monkeypatch
):
    """A cached event read with no projection signal keeps its blend and tier."""
    path = _write_record(tmp_path / "live.json", _open_entry(), _closed_entry())
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))
    opened = _read(None, league="nba").model_copy(
        update={"combined_probability": 0.72, "tier": "Strong play"}
    )
    assert opened.model_gate == ELIGIBLE_REASON
    assert "projection" not in {signal.key for signal in opened.signals or []}
    cached = EventReadsResponse(
        event_id="evt",
        market="player_points",
        source="snapshot",
        reads=[opened],
    ).model_dump(mode="json")

    async def fake_get(_key):
        return cached

    monkeypatch.setattr("app.services.event_reads.cache_service.get", fake_get)
    _write_record(path, _closed_entry(), _closed_entry())
    result = asyncio.run(get_event_reads("evt", market="player_points", league="nba"))
    served = result.reads[0]
    assert served.model_gate == NO_RECORDED_EDGE
    assert served.combined_probability == pytest.approx(0.72)
    assert served.tier == "Strong play"


def test_build_nba_signals_ignores_a_number_the_record_closes():
    """A caller that passes a raw number does not move the blend."""
    shared = dict(
        side="over",
        line=24.5,
        player_name=_PLAYER,
        market_probability=0.58,
        league="nba",
        market="player_points",
    )
    with_number, with_p, with_total = build_nba_signals(projected_value=40.0, **shared)
    without, plain_p, plain_total = build_nba_signals(projected_value=None, **shared)
    assert [signal.key for signal in with_number] == [signal.key for signal in without]
    assert "projection" not in {signal.key for signal in with_number}
    assert with_p == plain_p
    assert with_total == plain_total


def test_build_nba_signals_includes_the_slot_when_the_record_is_open(tmp_path, monkeypatch):
    path = _write_record(tmp_path / "open.json", _open_entry(), _closed_entry())
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))
    shared = dict(
        side="over",
        line=_LINE,
        player_name=_PLAYER,
        market_probability=0.58,
        league="nba",
        market="player_points",
    )
    signals, with_p, with_total = build_nba_signals(projected_value=30.0, **shared)
    _plain, plain_p, plain_total = build_nba_signals(projected_value=None, **shared)
    assert [signal.key for signal in signals][-1] == "projection"
    assert signals[-1].value == "30.0"
    assert with_p != plain_p
    assert with_total != plain_total


def test_wnba_read_and_top_read_use_the_passed_league(tmp_path, monkeypatch):
    path = _write_record(tmp_path / "wnba.json", _closed_entry(), _open_entry())
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))
    wnba = _read(30.0, league="wnba")
    nba = _read(30.0, league="nba")
    assert wnba.model_gate == ELIGIBLE_REASON
    assert nba.model_gate == NO_RECORDED_EDGE
    assert wnba.combined_probability != nba.combined_probability
    payload = {
        "picks": [
            {
                "event_id": "evt",
                "player_name": _PLAYER,
                "metric": "points",
                "direction": "over",
                "threshold": _LINE,
                "probability": 0.72,
            }
        ]
    }
    assert best_top_reads(payload, league="wnba")["evt"].model_gate == ELIGIBLE_REASON
    assert best_top_reads(payload, league="nba")["evt"].model_gate == NO_RECORDED_EDGE


def test_image_candidates_include_the_copied_data_dir():
    image_module = Path("/app/app/services/model_eligibility.py")
    candidates = _candidate_record_paths(image_module)
    assert candidates[0] == Path("/app/data/model_eligibility.json")
    assert candidates.count(Path("/app/data/model_eligibility.json")) == 1
    assert Path("/data/model_eligibility.json") in candidates
    repo_module = Path(eligibility.__file__).resolve()
    repo_candidates = _candidate_record_paths(repo_module)
    shipped = repo_module.parents[3] / "data" / "model_eligibility.json"
    assert shipped in repo_candidates
    assert shipped.is_file()


def test_load_cache_stays_bounded_and_failed_reads_are_not_stored(tmp_path: Path):
    for index in range(_LOAD_CACHE_MAX + 4):
        path = tmp_path / f"{index}.json"
        path.write_text(json.dumps({"nba": {"player_points": _closed_entry()}}), encoding="utf-8")
        assert is_model_eligible("nba", "player_points", record_path=path).reason == NO_RECORDED_EDGE
    assert len(eligibility._LOAD_CACHE) == _LOAD_CACHE_MAX
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert is_model_eligible("nba", "player_points", record_path=broken).reason == RECORD_UNREADABLE
    assert len(eligibility._LOAD_CACHE) == _LOAD_CACHE_MAX


def test_extra_evidence_key_fails_closed_when_the_entry_keys_are_exact(tmp_path: Path):
    """An extra evidence key is malformed even when the entry keys are exact."""
    evidence = {
        "ticket_id": "SPO-164",
        "hit_rate": 0.57,
        "roi": 0.04,
        "ci": [0.51, 0.63],
        "n_dates": 40,
        "source": "lab",
    }
    entry = {
        "eligible": True,
        "evidence": evidence,
        "recorded_at": "2026-12-02T03:38:00Z",
    }
    path = tmp_path / "evidence.json"
    path.write_text(
        json.dumps({"nba": {"player_points": entry}, "wnba": {"player_points": _closed_entry()}}),
        encoding="utf-8",
    )
    from app.services.model_eligibility import MALFORMED_ENTRY, gate_model_projection

    decision = is_model_eligible("nba", "player_points", record_path=path)
    gated = gate_model_projection(
        "nba", "player_points", projected_value=30.0, line=24.5, record_path=path
    )
    assert decision.reason == MALFORMED_ENTRY
    assert gated.projected_value is None


def test_a_missing_line_does_not_emit_a_null_projection_slot(tmp_path, monkeypatch):
    path = _write_record(tmp_path / "open.json", _open_entry(), _closed_entry())
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))
    signals, combined, _total = build_nba_signals(
        side="over",
        line=None,
        player_name=_PLAYER,
        market_probability=0.58,
        projected_value=30.0,
        league="nba",
        market="player_points",
    )
    assert "projection" not in {signal.key for signal in signals}
    assert combined is not None


def test_points_board_copies_a_recorded_under():
    recorded = load_odds_fixture(RECORDED_PLAYER_POINTS)
    source = recorded["bookmakers"][0]["markets"][0]["outcomes"][1]
    assert source["name"] == "Under"
    copied = _books()[0]["markets"][0]["outcomes"][1]
    assert copied["name"] == "Under"
    assert copied["price"] == source["price"]
    assert copied["description"] == _PLAYER
    assert copied["point"] == _LINE
