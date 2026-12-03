"""Second-pass probes for the projection-only blend clear at 60cdba2. No network."""

from __future__ import annotations

import asyncio

import pytest

from app.models.schemas import DailyPick, EventReadsResponse, PickSignal, PropRead
from app.services import model_eligibility as eligibility
from app.services.daily_analysis import DailyAnalysisService
from app.services.event_reads import get_event_reads
from app.services.model_eligibility import NO_RECORDED_EDGE
from app.services.pick_signals import build_nba_signals, projection_adjustment
from tests.test_spo165_model_gate import (
    _LINE,
    _PLAYER,
    _books,
    _closed_entry,
    _open_entry,
    _write_record,
)


@pytest.fixture(autouse=True)
def _clear_eligibility_cache():
    eligibility._LOAD_CACHE.clear()
    yield
    eligibility._LOAD_CACHE.clear()


def _pick(**updates) -> DailyPick:
    fields = dict(
        player_name=_PLAYER,
        event_id="evt",
        home_team="Los Angeles Lakers",
        away_team="Golden State Warriors",
        commence_time="2026-03-30T02:00:00Z",
        metric="points",
        threshold=_LINE,
        direction="over",
        probability=0.72,
        n_games=20,
        bookmakers_count=1,
        combined_probability=0.70,
        tier="Strong play",
        model_gate="eligible",
        has_projection=False,
        projected_value=None,
        signals=[PickSignal(key="market", label="Market", value="50%", verdict="neutral")],
    )
    fields.update(updates)
    return DailyPick(**fields)


def _payload(*picks: DailyPick) -> dict:
    return {
        "date": "2026-03-30",
        "analyzed_at": "2026-03-30T00:00:00+00:00",
        "total_picks": len(picks),
        "picks": [pick.model_dump(mode="json") for pick in picks],
        "stats": None,
        "message": None,
    }


def _serve_daily(monkeypatch, *picks: DailyPick):
    body = _payload(*picks)

    async def fake_get(_key):
        return body

    monkeypatch.setattr("app.services.daily_analysis.cache_service.get", fake_get)
    monkeypatch.delenv("MODEL_ELIGIBILITY_PATH", raising=False)
    result = asyncio.run(
        DailyAnalysisService().run_daily_analysis(
            date="2026-03-30",
            use_cache=True,
            tz_offset_minutes=0,
            league="nba",
        )
    )
    return {pick.player_name: pick for pick in result.picks}


def _serve_reads(monkeypatch, *reads: PropRead):
    body = EventReadsResponse(
        event_id="evt",
        market="player_points",
        source="snapshot",
        reads=list(reads),
    ).model_dump(mode="json")

    async def fake_get(_key):
        return body

    monkeypatch.setattr("app.services.event_reads.cache_service.get", fake_get)
    monkeypatch.delenv("MODEL_ELIGIBILITY_PATH", raising=False)
    result = asyncio.run(get_event_reads("evt", market="player_points", league="nba"))
    return {read.player: read for read in result.reads}


def _market() -> PickSignal:
    return PickSignal(key="market", label="Market", value="50%", verdict="neutral")


def _projection(value: str | None = "30.0") -> PickSignal:
    return PickSignal(key="projection", label="Projection", value=value, verdict="supports")


def test_a_stored_projection_nulls_the_blend_on_daily_picks_and_event_reads(monkeypatch):
    """A projection signal or a stored projected_value clears the blend. Neither keeps it."""
    by_name = _serve_daily(
        monkeypatch,
        _pick(
            player_name="Signal And Value",
            has_projection=True,
            projected_value=30.0,
            edge=1.5,
            signals=[_market(), _projection()],
        ),
        _pick(
            player_name="Value Only",
            has_projection=True,
            projected_value=30.0,
            edge=1.5,
            signals=[_market()],
        ),
        _pick(
            player_name="Signal Only",
            projected_value=None,
            signals=[_market(), _projection()],
        ),
        _pick(player_name="No Projection"),
    )
    for name in ("Signal And Value", "Value Only", "Signal Only"):
        served = by_name[name]
        assert served.combined_probability is None
        assert served.tier is None
        assert served.projected_value is None
        assert served.model_gate == NO_RECORDED_EDGE
        assert "projection" not in {signal.key for signal in served.signals or []}
    kept = by_name["No Projection"]
    assert kept.combined_probability == pytest.approx(0.70)
    assert kept.tier == "Strong play"
    assert kept.model_gate == NO_RECORDED_EDGE
    assert kept.projected_value is None

    by_player = _serve_reads(
        monkeypatch,
        PropRead(
            player="With Signal",
            market="player_points",
            line=_LINE,
            side="over",
            combined_probability=0.81,
            tier="Strong play",
            model_gate="eligible",
            signals=[_market(), _projection()],
        ),
        PropRead(
            player="No Signal",
            market="player_points",
            line=_LINE,
            side="over",
            combined_probability=0.70,
            tier="Strong play",
            model_gate="eligible",
            signals=[_market()],
        ),
    )
    assert by_player["With Signal"].combined_probability is None
    assert by_player["With Signal"].tier is None
    assert by_player["With Signal"].model_gate == NO_RECORDED_EDGE
    assert by_player["No Signal"].combined_probability == pytest.approx(0.70)
    assert by_player["No Signal"].tier == "Strong play"
    assert by_player["No Signal"].model_gate == NO_RECORDED_EDGE


def test_projected_value_zero_still_counts_as_a_used_projection(monkeypatch):
    """0.0 is a stored model number. A truthiness check would keep the blend."""
    served = _serve_daily(
        monkeypatch,
        _pick(
            player_name="Zero",
            has_projection=True,
            projected_value=0.0,
            edge=0.0 - _LINE,
            combined_probability=0.66,
            tier="Playable",
            signals=[_market()],
        ),
    )["Zero"]
    assert served.projected_value is None
    assert served.combined_probability is None
    assert served.tier is None
    assert served.model_gate == NO_RECORDED_EDGE


def test_a_zero_weight_projection_signal_still_clears_the_blend(monkeypatch):
    """Edge 0 adds a projection signal and a zero adjustment. The signal still clears the blend."""
    assert projection_adjustment(0.0) == 0.0
    served = _serve_daily(
        monkeypatch,
        _pick(
            player_name="Zero Weight",
            projected_value=None,
            combined_probability=0.70,
            signals=[_market(), _projection("0.0")],
        ),
    )["Zero Weight"]
    assert served.combined_probability is None
    assert served.tier is None
    assert served.model_gate == NO_RECORDED_EDGE
    assert "projection" not in {signal.key for signal in served.signals or []}

    read = _serve_reads(
        monkeypatch,
        PropRead(
            player="Zero Weight",
            market="player_points",
            line=_LINE,
            side="over",
            combined_probability=0.70,
            tier="Strong play",
            model_gate="eligible",
            signals=[_market(), _projection(None)],
        ),
    )["Zero Weight"]
    assert read.combined_probability is None
    assert read.tier is None
    assert read.model_gate == NO_RECORDED_EDGE


def test_missing_signals_keep_the_blend_unless_a_projected_value_is_stored(monkeypatch):
    """A missing signals list is not a projection signal. 0.0 on the pick still clears it."""
    by_name = _serve_daily(
        monkeypatch,
        _pick(player_name="Missing Signals", signals=None, projected_value=None),
        _pick(
            player_name="Missing Signals Zero",
            signals=None,
            projected_value=0.0,
            has_projection=True,
            combined_probability=0.66,
            tier="Playable",
        ),
    )
    kept = by_name["Missing Signals"]
    assert kept.signals is None
    assert kept.combined_probability == pytest.approx(0.70)
    assert kept.tier == "Strong play"
    assert kept.model_gate == NO_RECORDED_EDGE
    cleared = by_name["Missing Signals Zero"]
    assert cleared.combined_probability is None
    assert cleared.tier is None
    assert cleared.model_gate == NO_RECORDED_EDGE

    read = _serve_reads(
        monkeypatch,
        PropRead(
            player="Missing Signals",
            market="player_points",
            line=_LINE,
            side="over",
            combined_probability=0.70,
            tier="Strong play",
            model_gate="eligible",
            signals=None,
        ),
    )["Missing Signals"]
    assert read.signals is None
    assert read.combined_probability == pytest.approx(0.70)
    assert read.tier == "Strong play"
    assert read.model_gate == NO_RECORDED_EDGE


def test_a_kept_blend_equals_the_blend_built_with_no_model_number(tmp_path, monkeypatch):
    """The number left on the board is the no-projection blend. The with-model number is not served."""
    path = _write_record(tmp_path / "open.json", _open_entry(), _closed_entry())
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))
    shared = dict(
        side="over",
        line=_LINE,
        player_name=_PLAYER,
        bookmakers=_books(),
        market_probability=0.58,
        league="nba",
        market="player_points",
    )
    with_signals, with_p, _with_total = build_nba_signals(projected_value=30.0, **shared)
    plain_signals, plain_p, _plain_total = build_nba_signals(projected_value=None, **shared)
    zero_signals, zero_p, _zero_total = build_nba_signals(projected_value=_LINE, **shared)
    assert with_p != plain_p
    assert "projection" in {signal.key for signal in with_signals}
    assert "projection" not in {signal.key for signal in plain_signals}
    assert "projection" in {signal.key for signal in zero_signals}
    assert zero_p == plain_p

    _write_record(path, _closed_entry(), _closed_entry())
    closed_signals, closed_p, _closed_total = build_nba_signals(projected_value=30.0, **shared)
    assert "projection" not in {signal.key for signal in closed_signals}
    assert closed_p == plain_p

    by_name = _serve_daily(
        monkeypatch,
        _pick(
            player_name="Plain",
            combined_probability=plain_p,
            tier="Playable",
            signals=plain_signals,
        ),
        _pick(
            player_name="With Model",
            combined_probability=with_p,
            tier="Strong play",
            has_projection=True,
            projected_value=30.0,
            edge=30.0 - _LINE,
            signals=with_signals,
        ),
        _pick(
            player_name="Zero Edge",
            combined_probability=zero_p,
            tier="Playable",
            has_projection=True,
            projected_value=_LINE,
            edge=0.0,
            signals=zero_signals,
        ),
    )
    kept = by_name["Plain"]
    assert kept.combined_probability == plain_p
    assert kept.combined_probability != with_p
    assert kept.model_gate == NO_RECORDED_EDGE
    assert "projection" not in {signal.key for signal in kept.signals or []}
    assert by_name["With Model"].combined_probability is None
    # Edge 0 does not move the number, and the signal is still present, so the blend is not kept.
    assert zero_p == plain_p
    assert by_name["Zero Edge"].combined_probability is None
    assert by_name["Zero Edge"].tier is None
    assert by_name["Zero Edge"].model_gate == NO_RECORDED_EDGE
