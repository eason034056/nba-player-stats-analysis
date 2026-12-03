"""QA gaps for SPO-165. No network. No hand-typed odds body.

Cases the PR tests already cover are not repeated. An xfail here is a
gap: the assertion is the behavior the gate should have, and the test
fails because the current code does not do that.
"""

from __future__ import annotations

import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.models.schemas import EventReadsResponse, PropRead
from app.services import model_eligibility as eligibility
from app.services.daily_analysis import DailyAnalysisService
from app.services.event_reads import _read_for_player, get_event_reads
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
from tests.test_spo165_model_gate import _PROJECTION, _points_pick

_EVIDENCE = {
    "ticket_id": "SPO-164",
    "hit_rate": 0.57,
    "roi": 0.04,
    "ci": [0.51, 0.63],
    "n_dates": 40,
}
_OPEN = {
    "eligible": True,
    "evidence": _EVIDENCE,
    "recorded_at": "2026-12-02T03:38:00Z",
}
_CLOSED = {"eligible": False, "evidence": None, "recorded_at": None}


@pytest.fixture(autouse=True)
def _clear_eligibility_cache():
    eligibility._LOAD_CACHE.clear()
    yield
    eligibility._LOAD_CACHE.clear()


def _write(path: Path, document: object) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _nba_points(entry: dict) -> dict:
    return {"nba": {"player_points": entry}, "wnba": {"player_points": _CLOSED}}


def test_empty_whitespace_null_and_non_object_files_fail_closed(tmp_path: Path):
    """These files are ineligible and do not raise."""
    samples = {
        "empty.json": "",
        "whitespace.json": " \n\t",
        "null.json": "null",
        "array.json": "[1]",
        "number.json": "1",
        "string.json": '"nba"',
    }
    for name, text in samples.items():
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        decision = is_model_eligible("nba", "player_points", record_path=path)
        gated = gate_model_projection(
            "nba",
            "player_points",
            projected_value=30.0,
            projected_minutes=32.0,
            line=24.5,
            record_path=path,
        )
        assert decision.eligible is False
        assert decision.reason == RECORD_UNREADABLE
        assert gated.projected_value is None
        assert gated.edge is None
        assert gated.model_gate == RECORD_UNREADABLE


def test_wrong_eligible_types_fail_closed(tmp_path: Path):
    """A string or a 1 is not the boolean true."""
    for name, flag in (("string-true.json", "true"), ("one.json", 1), ("yes.json", "yes")):
        path = _write(
            tmp_path / name,
            _nba_points(
                {"eligible": flag, "evidence": _EVIDENCE, "recorded_at": "2026-12-02T03:38:00Z"}
            ),
        )
        decision = is_model_eligible("nba", "player_points", record_path=path)
        assert decision.eligible is False
        assert decision.reason == MALFORMED_ENTRY


def test_missing_league_missing_market_and_bad_callers_do_not_raise(tmp_path: Path):
    path = _write(tmp_path / "partial.json", {"wnba": {"player_rebounds": _CLOSED}})
    missing_league = is_model_eligible("nba", "player_points", record_path=path)
    missing_market = is_model_eligible("wnba", "player_points", record_path=path)
    assert missing_league.reason == UNKNOWN_LEAGUE
    assert missing_market.reason == UNKNOWN_MARKET
    assert is_model_eligible(None, "player_points").reason == UNKNOWN_LEAGUE
    assert is_model_eligible("nba", None).reason == UNKNOWN_MARKET
    assert is_model_eligible(1, 1).reason == UNKNOWN_LEAGUE


def test_directory_is_ineligible_and_does_not_raise(tmp_path: Path):
    folder = tmp_path / "record.json"
    folder.mkdir()
    decision = is_model_eligible("nba", "player_points", record_path=folder)
    gated = gate_model_projection(
        "nba", "player_points", projected_value=30.0, line=24.5, record_path=folder
    )
    assert decision.reason == RECORD_MISSING
    assert gated.projected_value is None


def test_unreadable_file_is_ineligible_and_does_not_raise(tmp_path: Path):
    path = _write(tmp_path / "secret.json", _nba_points(_OPEN))
    path.chmod(0)
    try:
        decision = is_model_eligible("nba", "player_points", record_path=path)
        gated = gate_model_projection(
            "nba", "player_points", projected_value=30.0, line=24.5, record_path=path
        )
    finally:
        path.chmod(0o644)
    assert decision.eligible is False
    assert decision.reason == RECORD_UNREADABLE
    assert gated.projected_value is None


@pytest.mark.xfail(
    reason="A failed read is cached by path, mtime_ns, and size. chmod does not change those, so a file that is readable again stays unreadable.",
    strict=True,
)
def test_chmod_back_to_readable_is_seen_without_a_new_mtime(tmp_path: Path):
    path = _write(tmp_path / "secret.json", _nba_points(_OPEN))
    path.chmod(0)
    assert is_model_eligible("nba", "player_points", record_path=path).reason == RECORD_UNREADABLE
    path.chmod(0o644)
    decision = is_model_eligible("nba", "player_points", record_path=path)
    assert decision.eligible is True
    assert decision.reason == ELIGIBLE_REASON


def test_deleted_file_does_not_keep_a_previous_eligible_result(tmp_path: Path):
    path = _write(tmp_path / "live.json", _nba_points(_OPEN))
    assert is_model_eligible("nba", "player_points", record_path=path).eligible is True
    path.unlink()
    decision = is_model_eligible("nba", "player_points", record_path=path)
    gated = gate_model_projection(
        "nba", "player_points", projected_value=30.0, line=24.5, record_path=path
    )
    assert decision.reason == RECORD_MISSING
    assert gated.projected_value is None
    assert gated.has_projection is False


def test_same_mtime_with_a_new_size_reloads(tmp_path: Path):
    path = _write(tmp_path / "flip.json", _nba_points(_OPEN))
    assert is_model_eligible("nba", "player_points", record_path=path).eligible is True
    stamp = path.stat()
    path.write_text(json.dumps(_nba_points(_CLOSED)), encoding="utf-8")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    decision = is_model_eligible("nba", "player_points", record_path=path)
    assert decision.eligible is False
    assert decision.reason == NO_RECORDED_EDGE


@pytest.mark.xfail(
    reason="The load cache key is path + mtime_ns + size. A same-length rewrite that keeps mtime_ns still returns the previous document, including eligible=true.",
    strict=True,
)
def test_same_mtime_and_same_size_rewrite_is_not_served_stale(tmp_path: Path):
    opened = json.dumps(_nba_points(_OPEN))
    closed = json.dumps(_nba_points(_CLOSED))
    closed = closed + (" " * (len(opened) - len(closed)))
    assert len(closed) == len(opened)
    assert json.loads(closed)["nba"]["player_points"]["eligible"] is False
    path = tmp_path / "flip.json"
    path.write_text(opened, encoding="utf-8")
    assert is_model_eligible("nba", "player_points", record_path=path).eligible is True
    stamp = path.stat()
    path.write_text(closed, encoding="utf-8")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    decision = is_model_eligible("nba", "player_points", record_path=path)
    gated = gate_model_projection(
        "nba", "player_points", projected_value=30.0, line=24.5, record_path=path
    )
    assert decision.eligible is False
    assert gated.projected_value is None


@pytest.mark.xfail(
    reason="Required keys are checked with <=, so an otherwise valid true entry with an extra key stays eligible.",
    strict=True,
)
def test_extra_keys_fail_closed(tmp_path: Path):
    entry = dict(_OPEN)
    entry["note"] = "not in the contract"
    evidence = dict(_EVIDENCE)
    evidence["source"] = "lab"
    entry["evidence"] = evidence
    path = _write(tmp_path / "extra.json", _nba_points(entry))
    decision = is_model_eligible("nba", "player_points", record_path=path)
    gated = gate_model_projection(
        "nba", "player_points", projected_value=30.0, line=24.5, record_path=path
    )
    assert decision.eligible is False
    assert decision.reason == MALFORMED_ENTRY
    assert gated.projected_value is None


@pytest.mark.parametrize(
    "market",
    ["points", "pts", "PRA", "pra", "player points", "threes_made", "ftm", "fgm", "dd"],
)
def test_csv_and_shorthand_names_do_not_match_the_record(market: str):
    assert is_model_eligible("nba", market).reason == UNKNOWN_MARKET


def test_odds_keys_callers_actually_pass_match_the_closed_record():
    """Daily analysis and event reads pass Odds API keys, not CSV columns."""
    for market in (
        "player_points",
        " Player_Points ",
        "player_threes",
        "player_points_rebounds_assists",
        "player_frees_made",
        "player_field_goals",
        "player_double_double",
    ):
        assert is_model_eligible("nba", market).reason == NO_RECORDED_EDGE
    assert is_model_eligible(" WNBA ", " player_points ").reason == NO_RECORDED_EDGE


def test_non_finite_and_boolean_projection_values_are_dropped(tmp_path: Path):
    path = _write(tmp_path / "open.json", _nba_points(_OPEN))
    for value in (float("nan"), float("inf"), True, "30", None):
        gated = gate_model_projection(
            "nba",
            "player_points",
            projected_value=value,
            projected_minutes=True,
            line=True,
            record_path=path,
        )
        assert gated.has_projection is False
        assert gated.projected_value is None
        assert gated.edge is None
        assert gated.model_gate == ELIGIBLE_REASON


def test_ineligible_pick_matches_the_no_projection_pick_except_model_gate():
    """Default-off byte identity for one daily pick, apart from model_gate."""
    plain = _points_pick(None).model_dump(mode="json")
    blocked = _points_pick(_PROJECTION).model_dump(mode="json")
    assert plain["model_gate"] == blocked["model_gate"] == NO_RECORDED_EDGE
    plain.pop("model_gate")
    blocked.pop("model_gate")
    assert plain == blocked
    assert plain["projected_value"] is None
    assert plain["edge"] is None
    assert plain["has_projection"] is False
    assert "projection" not in {signal["key"] for signal in plain["signals"]}


def test_event_read_asks_the_nba_record_even_when_only_wnba_is_eligible(tmp_path, monkeypatch):
    """_read_for_player has no league argument. It always asks for nba."""
    path = _write(tmp_path / "wnba-only.json", {"wnba": {"player_points": _OPEN}})
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))
    from tests.test_spo165_model_gate import _read

    read = _read(30.0)
    untouched = _read(None)
    assert read.model_gate == UNKNOWN_LEAGUE
    assert read.combined_probability == untouched.combined_probability


def test_env_override_beats_the_shipped_file(tmp_path, monkeypatch):
    path = _write(tmp_path / "override.json", _nba_points(_CLOSED))
    monkeypatch.setenv("MODEL_ELIGIBILITY_PATH", str(path))
    assert resolve_record_path() == path


def test_docker_mount_is_preferred_when_that_file_exists(monkeypatch):
    """/app/data/model_eligibility.json wins over the repo-relative fallback."""
    mounted = Path("/app/data/model_eligibility.json")
    real = Path.is_file

    def fake(self: Path) -> bool:
        if self == mounted:
            return True
        return real(self)

    monkeypatch.setattr(Path, "is_file", fake)
    monkeypatch.delenv("MODEL_ELIGIBILITY_PATH", raising=False)
    assert resolve_record_path() == mounted


def test_image_fallback_parents_do_not_point_at_app_data():
    """In the image the module is /app/app/services/model_eligibility.py.

    parents[3] is then /, so the third candidate is /data/model_eligibility.json.
    The Dockerfile still works because /app/data is checked first.
    """
    image_module = Path("/app/app/services/model_eligibility.py")
    assert image_module.parents[2] == Path("/app")
    assert image_module.parents[3] == Path("/")
    assert image_module.parents[3] / "data" / "model_eligibility.json" == Path(
        "/data/model_eligibility.json"
    )


def test_concurrent_reads_agree_and_do_not_raise():
    def read_one(_: int):
        return is_model_eligible("nba", "player_points").reason

    with ThreadPoolExecutor(max_workers=8) as pool:
        reasons = list(pool.map(read_one, range(32)))
    assert reasons == [NO_RECORDED_EDGE] * 32


def test_wnba_daily_analysis_is_rejected_before_the_gate():
    service = DailyAnalysisService()
    with pytest.raises(ValueError, match="Unsupported league"):
        asyncio.run(service.run_daily_analysis(date="2026-03-30", league="wnba"))


@pytest.mark.xfail(
    reason="A daily-picks cache hit is returned as stored. The gate does not run again, so a number written while the market was open survives after the file is closed, until the 15 minute TTL.",
    strict=True,
)
def test_cached_daily_pick_is_regated_when_the_file_is_closed(monkeypatch):
    pick = _points_pick(None).model_copy(
        update={
            "has_projection": True,
            "projected_value": 30.0,
            "projected_minutes": 32.0,
            "edge": 1.5,
            "model_gate": ELIGIBLE_REASON,
        }
    )
    payload = {
        "date": "2026-03-30",
        "analyzed_at": "2026-03-30T00:00:00+00:00",
        "total_picks": 1,
        "picks": [pick.model_dump(mode="json")],
        "stats": None,
        "message": None,
    }

    async def fake_get(_key):
        return payload

    monkeypatch.setattr("app.services.daily_analysis.cache_service.get", fake_get)
    result = asyncio.run(
        DailyAnalysisService().run_daily_analysis(
            date="2026-03-30",
            use_cache=True,
            tz_offset_minutes=0,
            league="nba",
        )
    )
    assert result.picks[0].projected_value is None
    assert result.picks[0].edge is None
    assert result.picks[0].has_projection is False
    assert result.picks[0].model_gate == NO_RECORDED_EDGE


@pytest.mark.xfail(
    reason="Event-reads cache hits return the stored payload for 60 seconds and do not re-read the eligibility file.",
    strict=True,
)
def test_cached_event_read_reason_follows_the_file(monkeypatch):
    cached = EventReadsResponse(
        event_id="evt",
        market="player_points",
        source="snapshot",
        reads=[
            PropRead(
                player="Stephen Curry",
                market="player_points",
                line=24.5,
                side="over",
                combined_probability=0.8,
                model_gate=ELIGIBLE_REASON,
            )
        ],
    ).model_dump(mode="json")

    async def fake_get(_key):
        return cached

    monkeypatch.setattr("app.services.event_reads.cache_service.get", fake_get)
    result = asyncio.run(get_event_reads("evt", market="player_points"))
    assert result.reads[0].model_gate == NO_RECORDED_EDGE
    assert result.reads[0].combined_probability != 0.8


def test_top_read_does_not_copy_a_cached_projection_number():
    from app.services.daily_analysis import best_top_reads

    reads = best_top_reads(
        {
            "picks": [
                {
                    "event_id": "evt",
                    "player_name": "Stephen Curry",
                    "metric": "points",
                    "direction": "over",
                    "threshold": 24.5,
                    "probability": 0.72,
                    "projected_value": 40.0,
                    "edge": 15.5,
                    "has_projection": True,
                }
            ]
        }
    )
    dumped = reads["evt"].model_dump(mode="json")
    assert dumped["model_gate"] == NO_RECORDED_EDGE
    assert "projected_value" not in dumped
    assert "40" not in json.dumps(dumped)
