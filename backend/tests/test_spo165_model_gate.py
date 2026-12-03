"""SPO-165: a model number reaches a recommendation only when the record says so.

The checked-in record marks every market ineligible. These tests use that
file, plus temp files, and never call a network or a database.
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.picks import get_picks_today
from app.models.schemas import BulkPropBook, BulkPropPlayer, DailyPicksResponse
from app.services.daily_analysis import DailyAnalysisService, best_top_reads
from app.services.event_reads import _read_for_player, assemble_event_reads
from app.services.model_eligibility import (
    ELIGIBLE_REASON,
    MALFORMED_ENTRY,
    NO_RECORDED_EDGE,
    RECORD_MISSING,
    RECORD_UNREADABLE,
    UNKNOWN_LEAGUE,
    UNKNOWN_MARKET,
    gate_model_projection,
    is_model_eligible,
    resolve_record_path,
)
from tests.fixtures.odds_api import (
    RECORDED_PLAYER_POINTS,
    derive_line_board,
    load_odds_fixture,
)

_PLAYER = "Stephen Curry"
_LINE = 28.5
_PROJECTION = {
    _PLAYER: {
        "team": "GSW",
        "points": 30.0,
        "minutes": 32.0,
        "injury_status": "Probable",
        "opponent_rank": 5,
    }
}


def _shipped_path() -> Path:
    return Path(__file__).resolve().parents[2] / "data" / "model_eligibility.json"


def _evidence() -> dict:
    return {
        "ticket_id": "SPO-164",
        "hit_rate": 0.57,
        "roi": 0.04,
        "ci": [0.51, 0.63],
        "n_dates": 40,
    }


def _closed_entry() -> dict:
    return {"eligible": False, "evidence": None, "recorded_at": None}


def _open_entry() -> dict:
    return {
        "eligible": True,
        "evidence": _evidence(),
        "recorded_at": "2026-12-02T03:38:00Z",
    }


def _write_record(path: Path, nba_points: dict, wnba_points: dict) -> Path:
    """Write a two-league record. Rebounds stays closed in both leagues."""
    document = {}
    for league, points in (("nba", nba_points), ("wnba", wnba_points)):
        document[league] = {
            "player_points": points,
            "player_rebounds": _closed_entry(),
        }
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _books() -> list[dict]:
    books = derive_line_board([{_PLAYER: [_LINE]}])
    market = books[0]["markets"][0]
    recorded = load_odds_fixture(RECORDED_PLAYER_POINTS)
    under = copy.deepcopy(recorded["bookmakers"][0]["markets"][0]["outcomes"][1])
    under["description"] = _PLAYER
    under["point"] = _LINE
    market["outcomes"].append(under)
    return books


def _history() -> dict:
    values = [10, 40, 41, 42, 43, 44, 45, 20, 21, 22, 23]
    return {
        "p_over": 0.72,
        "p_under": 0.21,
        "n_games": 20,
        "season_mean": 27.0,
        "game_logs": [{"team": "Warriors", "value": value} for value in values],
    }


def _points_pick(projections):
    service = DailyAnalysisService()
    service._get_props_for_market = AsyncMock(return_value=_books())
    service.csv_service = MagicMock()
    service.csv_service.latest_position = MagicMock(return_value="PG")
    service.csv_service.get_player_stats = MagicMock(return_value=_history())
    picks, _players, _props = asyncio.run(
        service._analyze_single_event(
            event_id="evt-1",
            home_team="Los Angeles Lakers",
            away_team="Golden State Warriors",
            commence_time="2026-03-30T02:00:00Z",
            projections=projections,
            league="nba",
        )
    )
    points = [pick for pick in picks if pick.metric == "points"]
    assert len(points) == 1
    return points[0]


def _signal_keys(pick) -> list[str]:
    return [signal.key for signal in pick.signals]


class _ReadHistory:
    """Game-log stand-in for one event read. No defense lookup."""

    def get_player_stats(self, **_kwargs):
        return _history()


def _read(projected_value, league: str = "nba"):
    player = BulkPropPlayer(
        player=_PLAYER,
        line=_LINE,
        bookmakers_count=1,
        books=[
            BulkPropBook(
                bookmaker="fanduel",
                line=_LINE,
                over_odds=-110,
                under_odds=-110,
            )
        ],
    )
    return _read_for_player(
        market="player_points",
        player=player,
        csv_service=_ReadHistory(),
        home_team=None,
        away_team=None,
        projected_value=projected_value,
        league=league,
    )


def _unwrap(endpoint):
    while hasattr(endpoint, "__wrapped__"):
        endpoint = endpoint.__wrapped__
    return endpoint


def _bot_pick(monkeypatch, daily_pick):
    monkeypatch.setattr("app.api.picks.settings.bot_api_keys_premium", "prem-key")

    async def run_analysis(**_kwargs):
        return DailyPicksResponse(
            date="2026-03-30",
            analyzed_at="2026-03-30T00:00:00+00:00",
            total_picks=1,
            picks=[daily_pick],
        )

    monkeypatch.setattr(
        "app.api.picks.daily_analysis_service.run_daily_analysis",
        run_analysis,
    )
    endpoint = _unwrap(get_picks_today)
    response = asyncio.run(
        endpoint(
            request=type("Req", (), {"headers": {}})(),
            api_key="prem-key",
            tz_offset=0,
            min_confidence=0.65,
        )
    )
    assert response.total_picks == 1
    return response.picks[0]


def test_shipped_record_closes_every_market():
    """The file in the repo leaves NBA and WNBA closed, market by market."""
    path = _shipped_path()
    assert resolve_record_path() == path
    document = json.loads(path.read_text(encoding="utf-8"))
    assert set(document) == {"nba", "wnba"}
    assert set(document["nba"]) == set(document["wnba"])
    assert "player_points" in document["nba"]
    assert "player_double_double" in document["nba"]
    assert "player_frees_made" in document["nba"]

    for league, markets in document.items():
        for market, entry in markets.items():
            assert entry == _closed_entry()
            decision = is_model_eligible(league, market)
            assert decision.eligible is False
            assert decision.reason == NO_RECORDED_EDGE
            assert decision.evidence is None
            assert decision.recorded_at is None

    assert is_model_eligible("NBA", "Player_Points").reason == NO_RECORDED_EDGE
    assert is_model_eligible("nba", "player_turnovers").reason == UNKNOWN_MARKET
    assert is_model_eligible("nhl", "player_points").reason == UNKNOWN_LEAGUE
    assert is_model_eligible("", "player_points").reason == UNKNOWN_LEAGUE


def test_default_record_drops_a_model_number_on_every_recommendation_path():
    """A supplied model number does not change the non-model pick."""
    plain = _points_pick(None)
    blocked = _points_pick(_PROJECTION)

    assert blocked.has_projection is False
    assert blocked.projected_value is None
    assert blocked.projected_minutes is None
    assert blocked.edge is None
    assert blocked.model_gate == NO_RECORDED_EDGE
    assert blocked.direction == plain.direction == "over"
    assert blocked.probability == plain.probability
    assert blocked.combined_probability == plain.combined_probability
    assert blocked.combined_probability is not None
    assert _signal_keys(blocked) == _signal_keys(plain)
    assert "projection" not in _signal_keys(blocked)
    assert blocked.injury_status is None
    assert blocked.opponent_rank == plain.opponent_rank

    closed = _read(30.0)
    untouched = _read(None)
    assert closed.model_gate == NO_RECORDED_EDGE
    assert closed.combined_probability == untouched.combined_probability
    assert closed.combined_probability is not None
    assert [signal.key for signal in closed.signals] == [
        signal.key for signal in untouched.signals
    ]
    assert "projection" not in {signal.key for signal in closed.signals}

    reads = best_top_reads(
        {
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
    )
    assert reads["evt"].model_gate == NO_RECORDED_EDGE
    assert reads["evt"].probability == pytest.approx(0.72)


def test_event_reads_from_a_stored_snapshot_name_the_closed_gate():
    """The public reads builder stamps the reason and does not add a projection signal."""
    from tests.test_spo121_bulk_reads import _points_rows

    event_id, rows = _points_rows()
    payload = assemble_event_reads(event_id, rows, market="player_points")
    scored = [item for item in payload.reads if item.signals]
    assert scored
    for item in scored:
        assert item.model_gate == NO_RECORDED_EDGE
        assert [signal.key for signal in item.signals] != []
        assert "projection" not in {signal.key for signal in item.signals}


def test_eligible_nba_market_allows_the_model_number(monkeypatch, tmp_path):
    """A test record that records an edge lets that NBA market through."""
    path = _write_record(tmp_path / "open-nba.json", _open_entry(), _closed_entry())
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))

    opened = _points_pick(_PROJECTION)
    plain = _points_pick(None)
    assert opened.model_gate == ELIGIBLE_REASON
    assert opened.has_projection is True
    assert opened.projected_value == pytest.approx(30.0)
    assert opened.projected_minutes == pytest.approx(32.0)
    assert opened.edge == pytest.approx(opened.projected_value - opened.threshold)
    assert opened.direction == plain.direction
    assert opened.probability == plain.probability
    assert opened.combined_probability != plain.combined_probability
    assert _signal_keys(opened) == _signal_keys(plain) + ["projection"]
    assert opened.injury_status is None
    assert plain.has_projection is False
    assert plain.model_gate == ELIGIBLE_REASON

    opened_read = _read(30.0)
    plain_read = _read(None)
    assert opened_read.model_gate == ELIGIBLE_REASON
    assert opened_read.combined_probability != plain_read.combined_probability

    nba = is_model_eligible("nba", "player_points")
    wnba = is_model_eligible("wnba", "player_points")
    assert nba.eligible is True
    assert nba.evidence is not None
    assert nba.evidence.ticket_id == "SPO-164"
    assert nba.evidence.n_dates == 40
    assert wnba.eligible is False
    assert wnba.reason == NO_RECORDED_EDGE
    blocked_wnba = gate_model_projection(
        "wnba",
        "player_points",
        projected_value=30.0,
        line=_LINE,
    )
    assert blocked_wnba.has_projection is False
    assert blocked_wnba.projected_value is None
    assert blocked_wnba.model_gate == NO_RECORDED_EDGE

    reads = best_top_reads(
        {
            "picks": [
                {
                    "event_id": "points",
                    "player_name": _PLAYER,
                    "metric": "points",
                    "direction": "over",
                    "threshold": _LINE,
                    "probability": 0.80,
                },
                {
                    "event_id": "rebounds",
                    "player_name": _PLAYER,
                    "metric": "rebounds",
                    "direction": "over",
                    "threshold": 8.5,
                    "probability": 0.80,
                },
            ]
        }
    )
    assert reads["points"].model_gate == ELIGIBLE_REASON
    assert reads["rebounds"].model_gate == NO_RECORDED_EDGE


def test_eligible_wnba_market_does_not_open_the_nba_pick(monkeypatch, tmp_path):
    """The same market key in WNBA does not let an NBA pick use the model."""
    path = _write_record(tmp_path / "open-wnba.json", _closed_entry(), _open_entry())
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))

    pick = _points_pick(_PROJECTION)
    assert pick.has_projection is False
    assert pick.projected_value is None
    assert pick.model_gate == NO_RECORDED_EDGE
    assert is_model_eligible("WNBA", "player_points").eligible is True
    assert is_model_eligible("nba", "player_points").eligible is False


def test_bot_pick_copies_the_gate_and_hides_a_blocked_number(monkeypatch, tmp_path):
    """The bot response shows the reason, and the model number only when allowed."""
    blocked = _points_pick(_PROJECTION)
    bot = _bot_pick(monkeypatch, blocked)
    assert bot.projected_value is None
    assert bot.edge is None
    assert bot.model_gate == NO_RECORDED_EDGE
    assert "Projected" not in bot.reasoning

    path = _write_record(tmp_path / "open-nba.json", _open_entry(), _closed_entry())
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))
    opened = _points_pick(_PROJECTION)
    bot_open = _bot_pick(monkeypatch, opened)
    assert bot_open.model_gate == ELIGIBLE_REASON
    assert bot_open.projected_value == pytest.approx(30.0)
    assert bot_open.edge == pytest.approx(opened.edge)
    assert "Projected" in bot_open.reasoning


def test_missing_unreadable_and_malformed_records_fail_closed(monkeypatch, tmp_path):
    """A bad record never lets the model number onto a pick."""
    missing = tmp_path / "missing.json"
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(missing))
    pick = _points_pick(_PROJECTION)
    assert pick.has_projection is False
    assert pick.projected_value is None
    assert pick.model_gate == RECORD_MISSING
    assert is_model_eligible("nba", "player_points").reason == RECORD_MISSING
    assert is_model_eligible("wnba", "player_rebounds").reason == RECORD_MISSING

    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(broken))
    pick = _points_pick(_PROJECTION)
    assert pick.has_projection is False
    assert pick.model_gate == RECORD_UNREADABLE

    not_object = tmp_path / "list.json"
    not_object.write_text("[1]", encoding="utf-8")
    assert (
        is_model_eligible("nba", "player_points", record_path=not_object).reason
        == RECORD_UNREADABLE
    )

    half = tmp_path / "half.json"
    half.write_text(
        json.dumps(
            {
                "nba": {
                    "player_points": {
                        "eligible": True,
                        "evidence": None,
                        "recorded_at": None,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    gated = gate_model_projection(
        "nba",
        "player_points",
        projected_value=30.0,
        projected_minutes=32.0,
        line=_LINE,
        record_path=half,
    )
    assert gated.has_projection is False
    assert gated.projected_value is None
    assert gated.edge is None
    assert gated.model_gate == MALFORMED_ENTRY

    word = tmp_path / "word.json"
    word.write_text(
        json.dumps(
            {
                "nba": {
                    "player_points": {
                        "eligible": "yes",
                        "evidence": None,
                        "recorded_at": None,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    assert (
        is_model_eligible("nba", "player_points", record_path=word).reason
        == MALFORMED_ENTRY
    )

    short = {
        "eligible": True,
        "evidence": {
            "ticket_id": "SPO-164",
            "hit_rate": 0.57,
            "ci": [0.51, 0.63],
            "n_dates": 40,
        },
        "recorded_at": "2026-12-02T03:38:00Z",
    }
    no_roi = tmp_path / "no-roi.json"
    no_roi.write_text(json.dumps({"nba": {"player_points": short}}), encoding="utf-8")
    assert (
        is_model_eligible("nba", "player_points", record_path=no_roi).reason
        == MALFORMED_ENTRY
    )

    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(half))
    pick = _points_pick(_PROJECTION)
    assert pick.has_projection is False
    assert pick.model_gate == MALFORMED_ENTRY
