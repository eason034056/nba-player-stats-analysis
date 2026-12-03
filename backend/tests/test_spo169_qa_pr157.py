"""QA probes for PR 157 (SPO-169) at 3b6b121. No network. No invented odds."""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path

import pytest

from app.api.daily_picks import get_daily_picks
from app.api.nba import _events_with_top_reads, get_event_reads_route
from app.models.schemas import (
    DailyPick,
    DailyPicksResponse,
    EventReadsResponse,
    EventsResponse,
    PickSignal,
    PropRead,
)
from app.services import model_eligibility as eligibility
from app.services.daily_analysis import (
    DAILY_PICKS_CACHE_TTL,
    DailyAnalysisService,
    load_stored_top_reads,
    present_daily_picks,
    select_daily_picks,
)
from app.services.event_reads import (
    EVENT_READS_CACHE_TTL_SECONDS,
    assemble_event_reads,
    event_reads_cache_key,
    get_event_reads,
)
from app.services.model_eligibility import (
    ELIGIBLE_REASON,
    MALFORMED_ENTRY,
    NO_RECORDED_EDGE,
    RECORD_UNREADABLE,
    gate_model_projection,
    is_model_eligible,
    resolve_record_path,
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

_DOCKER_RECORD = Path("/app/data/model_eligibility.json")


@pytest.fixture(autouse=True)
def _clear_eligibility_cache():
    eligibility._LOAD_CACHE.clear()
    yield
    eligibility._LOAD_CACHE.clear()


def _daily_payload(*picks: DailyPick) -> dict:
    return {
        "date": "2026-03-30",
        "analyzed_at": "2026-03-30T00:00:00+00:00",
        "total_picks": len(picks),
        "picks": [pick.model_dump(mode="json") for pick in picks],
        "stats": None,
        "message": None,
    }


def _signal_keys(signals) -> set[str]:
    return {signal.key for signal in signals or []}


def _unwrap(endpoint):
    while hasattr(endpoint, "__wrapped__"):
        endpoint = endpoint.__wrapped__
    return endpoint


def test_closing_the_market_keeps_a_board_pick_whose_blend_never_used_a_projection(
    tmp_path, monkeypatch
):
    """A cached eligible pick with no projection stays on the published board.

    The blend was computed with the model term at zero. Closing the record
    refreshes model_gate and leaves combined_probability and tier in place,
    so select_daily_picks keeps the row. A pick that stored a projection
    loses that blend and leaves the board. The Redis body is not rewritten.
    An Out row stays, and its blend stays when it never used a projection.
    """
    path = _write_record(tmp_path / "live.json", _open_entry(), _closed_entry())
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))
    unused = _points_pick(None)
    used = _points_pick(_PROJECTION)
    assert unused.model_gate == ELIGIBLE_REASON
    assert unused.projected_value is None
    assert unused.has_projection is False
    assert "projection" not in _signal_keys(unused.signals)
    assert unused.combined_probability is not None
    assert unused.combined_probability >= 0.65
    assert unused.n_games >= 10
    assert "projection" in _signal_keys(used.signals)
    assert used.projected_value is not None

    healthy = unused
    with_model = used.model_copy(update={"player_name": "Projection Player"})
    out_row = healthy.model_copy(
        update={"player_name": "Out Player", "injury_status": "Out"}
    )
    assert select_daily_picks([healthy, with_model, out_row]) == [
        healthy,
        with_model,
        out_row,
    ]

    writes: list[object] = []

    async def fake_get(_key):
        return _daily_payload(healthy, with_model, out_row)

    async def fake_set(*args, **kwargs):
        writes.append((args, kwargs))

    monkeypatch.setattr("app.services.daily_analysis.cache_service.get", fake_get)
    monkeypatch.setattr("app.services.daily_analysis.cache_service.set", fake_set)
    _write_record(path, _closed_entry(), _closed_entry())
    result = asyncio.run(
        DailyAnalysisService().run_daily_analysis(
            date="2026-03-30",
            use_cache=True,
            tz_offset_minutes=0,
            league="nba",
        )
    )
    by_name = {pick.player_name: pick for pick in result.picks}
    plain = by_name[healthy.player_name]
    modeled = by_name["Projection Player"]
    assert plain.combined_probability == healthy.combined_probability
    assert plain.tier == healthy.tier
    assert plain.projected_value is None
    assert plain.model_gate == NO_RECORDED_EDGE
    assert "projection" not in _signal_keys(plain.signals)
    assert modeled.combined_probability is None
    assert modeled.projected_value is None
    presented = present_daily_picks(result)
    names = {pick.player_name for pick in presented.picks}
    assert healthy.player_name in names
    assert "Projection Player" not in names
    assert names == {healthy.player_name, "Out Player"}
    out = next(pick for pick in presented.picks if pick.player_name == "Out Player")
    assert out.combined_probability == healthy.combined_probability
    assert writes == []
    assert DAILY_PICKS_CACHE_TTL == 15 * 60


def test_event_read_without_a_projection_keeps_its_blend_when_the_market_closes(
    tmp_path, monkeypatch
):
    """assemble_event_reads never passes a projection. A read with no projection signal keeps its blend."""
    path = _write_record(tmp_path / "live.json", _open_entry(), _closed_entry())
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))
    plain = _read(None)
    modeled = _read(30.0)
    assert "projected_value=" not in inspect.getsource(assemble_event_reads)
    assert plain.model_gate == ELIGIBLE_REASON
    assert plain.combined_probability is not None
    assert "projection" not in _signal_keys(plain.signals)
    assert "projection" in _signal_keys(modeled.signals)
    cached = EventReadsResponse(
        event_id="evt",
        market="player_points",
        source="snapshot",
        reads=[plain, modeled],
    ).model_dump(mode="json")

    async def fake_get(_key):
        return cached

    monkeypatch.setattr("app.services.event_reads.cache_service.get", fake_get)
    _write_record(path, _closed_entry(), _closed_entry())
    result = asyncio.run(get_event_reads("evt", market="player_points", league="nba"))
    served_plain, served_model = result.reads
    assert served_plain.combined_probability == plain.combined_probability
    assert served_plain.tier == plain.tier
    assert served_plain.model_gate == NO_RECORDED_EDGE
    assert served_model.combined_probability is None
    assert "projection" not in _signal_keys(served_model.signals)
    assert len(result.reads) == 2
    assert EVENT_READS_CACHE_TTL_SECONDS == 60


def test_a_cache_written_while_closed_keeps_the_blend(monkeypatch):
    """Closing was already the stored reason, so the blend stays."""
    pick = DailyPick(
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
        model_gate=NO_RECORDED_EDGE,
        signals=[PickSignal(key="market", label="Market", value="50%", verdict="neutral")],
    )

    async def fake_get(_key):
        return _daily_payload(pick)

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
    served = result.picks[0]
    assert served.model_gate == NO_RECORDED_EDGE
    assert served.combined_probability == pytest.approx(0.70)
    assert select_daily_picks([served]) == [served]


def test_margin_and_n_picks_fail_the_exact_key_contract(tmp_path: Path):
    """A future metadata field on an otherwise valid open entry is malformed."""
    evidence = {
        "ticket_id": "SPO-164",
        "hit_rate": 0.57,
        "roi": 0.04,
        "ci": [0.51, 0.63],
        "n_dates": 40,
    }
    exact = {
        "eligible": True,
        "evidence": evidence,
        "recorded_at": "2026-12-02T03:38:00Z",
    }
    exact_path = tmp_path / "exact.json"
    exact_path.write_text(
        json.dumps({"nba": {"player_points": exact}, "wnba": {"player_points": _closed_entry()}}),
        encoding="utf-8",
    )
    assert is_model_eligible("nba", "player_points", record_path=exact_path).reason == ELIGIBLE_REASON

    for field, value in (("margin", 0.02), ("n_picks", 1200)):
        extra_evidence = dict(evidence)
        extra_evidence[field] = value
        entry = {
            "eligible": True,
            "evidence": extra_evidence,
            "recorded_at": "2026-12-02T03:38:00Z",
        }
        path = tmp_path / f"{field}.json"
        path.write_text(
            json.dumps(
                {"nba": {"player_points": entry}, "wnba": {"player_points": _closed_entry()}}
            ),
            encoding="utf-8",
        )
        decision = is_model_eligible("nba", "player_points", record_path=path)
        gated = gate_model_projection(
            "nba", "player_points", projected_value=30.0, line=24.5, record_path=path
        )
        assert decision.eligible is False
        assert decision.reason == MALFORMED_ENTRY
        assert gated.projected_value is None
        assert gated.model_gate == MALFORMED_ENTRY

    entry_level = dict(exact)
    entry_level["margin"] = 0.02
    entry_path = tmp_path / "entry-margin.json"
    entry_path.write_text(
        json.dumps(
            {"nba": {"player_points": entry_level}, "wnba": {"player_points": _closed_entry()}}
        ),
        encoding="utf-8",
    )
    assert (
        is_model_eligible("nba", "player_points", record_path=entry_path).reason
        == MALFORMED_ENTRY
    )


def test_wnba_daily_top_reads_raise_and_the_events_route_passes_nba(monkeypatch):
    """load_stored_top_reads(league='wnba') raises in the cache-key helper."""
    looked_up: list[str] = []

    async def fake_get(key):
        looked_up.append(key)
        return None

    monkeypatch.setattr("app.services.daily_analysis.cache_service.get", fake_get)
    with pytest.raises(ValueError, match="Unsupported league for daily-picks cache"):
        asyncio.run(load_stored_top_reads("2026-03-30", 0, league="wnba"))
    assert looked_up == []

    seen: list[str] = []

    async def record(date, offset, *, league="missing"):
        seen.append(league)
        assert date == "2026-03-30"
        assert offset == 0
        return {}

    monkeypatch.setattr("app.api.nba.load_stored_top_reads", record)
    response = EventsResponse(date="2026-03-30", events=[])
    asyncio.run(_events_with_top_reads(response, 0))
    assert seen == ["nba"]


def test_event_reads_redis_key_ignores_league(tmp_path, monkeypatch):
    """league='wnba' changes the gate and does not change nba:event-reads:v2."""
    path = _write_record(tmp_path / "split.json", _closed_entry(), _open_entry())
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))
    assert "league" not in inspect.signature(event_reads_cache_key).parameters
    assert event_reads_cache_key("evt", "player_points") == (
        "nba:event-reads:v2:evt:m=player_points"
    )
    cached = EventReadsResponse(
        event_id="evt",
        market="player_points",
        source="snapshot",
        reads=[
            PropRead(
                player=_PLAYER,
                market="player_points",
                line=_LINE,
                side="over",
                combined_probability=0.70,
                tier="Strong play",
                model_gate=ELIGIBLE_REASON,
                signals=[
                    PickSignal(key="market", label="Market", value="50%", verdict="neutral")
                ],
            )
        ],
    ).model_dump(mode="json")
    keys: list[str] = []

    async def fake_get(key):
        keys.append(key)
        return cached

    monkeypatch.setattr("app.services.event_reads.cache_service.get", fake_get)
    wnba = asyncio.run(get_event_reads("evt", market="player_points", league="wnba"))
    nba = asyncio.run(get_event_reads("evt", market="player_points", league="nba"))
    assert keys == [
        "nba:event-reads:v2:evt:m=player_points",
        "nba:event-reads:v2:evt:m=player_points",
    ]
    assert wnba.reads[0].model_gate == ELIGIBLE_REASON
    assert wnba.reads[0].combined_probability == pytest.approx(0.70)
    assert nba.reads[0].model_gate == NO_RECORDED_EDGE
    assert nba.reads[0].combined_probability == pytest.approx(0.70)
    assert nba.reads[0].tier == "Strong play"

    captured: dict[str, str] = {}

    async def route_reads(event_id, *, market=None, csv_service=None, league="missing"):
        captured["league"] = league
        return EventReadsResponse(
            event_id=event_id, market=market, source="snapshot", reads=[]
        )

    monkeypatch.setattr("app.api.nba.get_event_reads", route_reads)
    asyncio.run(_unwrap(get_event_reads_route)(object(), "123456", None))
    assert captured["league"] == "nba"


def test_oserror_on_app_data_falls_through_instead_of_unreadable(monkeypatch):
    """A stat error on /app/data tries the next candidate. The checkout file is used."""
    real_is_file = Path.is_file

    def raising(self: Path) -> bool:
        if self == _DOCKER_RECORD:
            raise OSError("cannot stat /app/data")
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", raising)
    monkeypatch.delenv("MODEL_ELIGIBILITY_PATH", raising=False)
    resolved = resolve_record_path()
    assert resolved != _DOCKER_RECORD
    assert resolved.name == "model_eligibility.json"
    decision = is_model_eligible("nba", "player_points")
    assert decision.reason == NO_RECORDED_EDGE
    assert decision.reason != RECORD_UNREADABLE


def test_oserror_on_the_chosen_path_is_unreadable(tmp_path: Path, monkeypatch):
    """Once a path is selected, is_file raising is unreadable, not a miss."""
    target = tmp_path / "only.json"
    target.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(target))
    real_is_file = Path.is_file

    def raising(self: Path) -> bool:
        if self == target:
            raise OSError("cannot stat chosen record")
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", raising)
    assert is_model_eligible("nba", "player_points").reason == RECORD_UNREADABLE


def test_daily_picks_route_reads_the_docker_record(monkeypatch):
    """GET /api/nba/daily-picks re-gates from /app/data, then present_daily_picks filters."""
    document = {
        "nba": {"player_points": _closed_entry()},
        "wnba": {"player_points": _closed_entry()},
    }
    body = json.dumps(document)
    repo = Path(eligibility.__file__).resolve().parents[3] / "data" / "model_eligibility.json"
    reads: list[Path] = []
    real_is_file = Path.is_file
    real_read_text = Path.read_text

    def is_file(self: Path) -> bool:
        if self == _DOCKER_RECORD:
            return True
        if self == repo:
            return False
        return real_is_file(self)

    def read_text(self: Path, *args, **kwargs) -> str:
        if self == _DOCKER_RECORD:
            reads.append(self)
            return body
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", is_file)
    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.delenv("MODEL_ELIGIBILITY_PATH", raising=False)

    healthy = DailyPick(
        player_name="Healthy Player",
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
        combined_probability=0.80,
        tier="Strong play",
        model_gate=ELIGIBLE_REASON,
        has_projection=True,
        projected_value=30.0,
        projected_minutes=32.0,
        edge=1.5,
        signals=[
            PickSignal(key="market", label="Market", value="50%", verdict="neutral"),
            PickSignal(key="projection", label="Projection", value="30.0", verdict="supports"),
        ],
    )
    out_row = healthy.model_copy(
        update={"player_name": "Out Player", "injury_status": "Out"}
    )
    payload = _daily_payload(healthy, out_row)

    async def fake_get(_key):
        return payload

    monkeypatch.setattr("app.services.daily_analysis.cache_service.get", fake_get)
    seen: list[int] = []
    real_present = present_daily_picks

    def wrapped(result, min_probability=0.65, min_games=10, *, league="nba"):
        seen.append(len(result.picks))
        return real_present(
            result, min_probability, min_games, league=league
        )

    monkeypatch.setattr("app.api.daily_picks.present_daily_picks", wrapped)
    response = asyncio.run(
        get_daily_picks(
            date="2026-03-30",
            tz_offset=0,
            refresh=False,
            min_probability=0.65,
            min_games=10,
        )
    )
    assert reads
    assert set(reads) == {_DOCKER_RECORD}
    assert seen == [2]
    assert response.total_picks == 1
    assert [pick.player_name for pick in response.picks] == ["Out Player"]
    served = response.picks[0]
    assert served.model_gate == NO_RECORDED_EDGE
    assert served.projected_value is None
    assert served.edge is None
    assert served.combined_probability is None
    assert "projection" not in _signal_keys(served.signals)
    dumped = served.model_dump(mode="json")
    assert dumped["projected_value"] is None
    assert dumped["projected_minutes"] is None
    assert dumped["edge"] is None


def test_points_under_is_the_recorded_fanduel_outcome_with_two_fields_rewritten():
    """The points board copies the fixture Under. Price is not typed in the test."""
    recorded = load_odds_fixture(RECORDED_PLAYER_POINTS)
    book = recorded["bookmakers"][0]
    source = book["markets"][0]["outcomes"][1]
    assert book["key"] == "fanduel"
    assert book["title"] == "FanDuel"
    assert source["name"] == "Under"
    assert source["description"] == "Dyson Daniels"
    assert source["price"] == -113
    assert source["point"] == 10.5
    copied = _books()[0]["markets"][0]["outcomes"][1]
    changed = {key for key in source if copied[key] != source[key]}
    assert changed == {"description", "point"}
    assert set(copied) == set(source)
    assert copied["description"] == _PLAYER
    assert copied["point"] == _LINE
    assert copied["price"] == source["price"]
    helper = inspect.getsource(_books)
    assert "load_odds_fixture" in helper
    assert "RECORDED_PLAYER_POINTS" in helper
    assert "-113" not in helper
    assert "-110" not in helper


def test_opening_the_gate_does_not_change_the_no_vig_market_signal(tmp_path, monkeypatch):
    """The market signal stays the de-vigged book price. Only the projection term moves."""
    closed_path = _write_record(tmp_path / "closed.json", _closed_entry(), _closed_entry())
    open_path = _write_record(tmp_path / "open.json", _open_entry(), _closed_entry())
    shared = dict(
        side="over",
        line=_LINE,
        player_name=_PLAYER,
        bookmakers=_books(),
        projected_value=30.0,
        league="nba",
        market="player_points",
    )
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(closed_path))
    closed_signals, closed_p, _closed_total = build_nba_signals(**shared)
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(open_path))
    open_signals, open_p, _open_total = build_nba_signals(**shared)
    assert closed_signals[0].key == open_signals[0].key == "market"
    assert closed_signals[0].value == open_signals[0].value
    assert closed_signals[0].verdict == open_signals[0].verdict
    assert "projection" not in _signal_keys(closed_signals)
    assert open_signals[-1].key == "projection"
    assert closed_p is not None and open_p is not None
    assert closed_p != open_p
