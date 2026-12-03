"""Fail-closed gate for model numbers on a recommendation.

The checked-in record is ``data/model_eligibility.json``. It is a serving
input, like the game-log CSV, so this module lives next to the pick
writers. ``backend/app/ml`` is the offline trainer. The API process must
not import that package, so the record does not live there.

Keys are a league (``nba`` or ``wnba``) and an odds market key
(``player_points``, not the CSV metric ``points``). Each entry has
``eligible``, ``evidence``, and ``recorded_at``. ``evidence`` is null
unless ``eligible`` is true, and then it must name the ticket, the hit
rate, the ROI, the confidence interval, and the number of dates.

A missing file, a file that is not readable JSON, an unknown league, an
unknown market, or a malformed entry is ineligible. ``gate_model_projection``
is the only function that may copy a model number onto recommendation
fields. When the market is ineligible it returns empty projection fields
and a machine-readable reason.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from pathlib import Path

NO_RECORDED_EDGE = "ineligible: no recorded edge vs line"
RECORD_MISSING = "ineligible: eligibility record missing"
RECORD_UNREADABLE = "ineligible: eligibility record unreadable"
UNKNOWN_LEAGUE = "ineligible: unknown league"
UNKNOWN_MARKET = "ineligible: unknown market"
MALFORMED_ENTRY = "ineligible: malformed eligibility entry"
ELIGIBLE_REASON = "eligible"

_ENTRY_KEYS = frozenset({"eligible", "evidence", "recorded_at"})
_EVIDENCE_KEYS = frozenset({"ticket_id", "hit_rate", "roi", "ci", "n_dates"})

# path, mtime_ns, size -> (document, error reason or None)
_LOAD_CACHE: dict[tuple[str, int, int], tuple[dict | None, str | None]] = {}


@dataclass(frozen=True)
class Evidence:
    """The recorded comparison of the model with the line.

    ``ci_low`` and ``ci_high`` are the two ends of ``ci`` on the record.
    ``n_dates`` is how many dates that comparison used.
    """

    ticket_id: str
    hit_rate: float
    roi: float
    ci_low: float
    ci_high: float
    n_dates: int
    recorded_at: str


@dataclass(frozen=True)
class Eligibility:
    """Whether a model number may feed one league and market.

    ``eligible`` is false unless the record says true and the evidence
    block is complete. ``reason`` is the machine-readable string the API
    copies onto the recommendation.
    """

    eligible: bool
    reason: str
    evidence: Evidence | None = None
    recorded_at: str | None = None


@dataclass(frozen=True)
class GatedProjection:
    """Projection fields a recommendation is allowed to show.

    ``has_projection`` is true only when the market is eligible and a
    finite model number was supplied. ``edge`` is that number minus the
    line. ``model_gate`` is the eligibility reason.
    """

    has_projection: bool
    projected_value: float | None
    projected_minutes: float | None
    edge: float | None
    model_gate: str


def resolve_record_path() -> Path:
    """Path of the eligibility record.

    ``MODEL_ELIGIBILITY_PATH`` wins when it is set. That is how a test
    points at its own file. Otherwise a file mounted at
    ``/app/data/model_eligibility.json`` wins, and then
    ``data/model_eligibility.json`` in the repo.

    Returns:
        The path to read. The file does not have to exist. A missing
        file is ineligible.
    """
    override = os.environ.get("MODEL_ELIGIBILITY_PATH", "").strip()
    if override:
        return Path(override)
    mounted = Path("/app/data/model_eligibility.json")
    if mounted.is_file():
        return mounted
    return Path(__file__).resolve().parents[3] / "data" / "model_eligibility.json"


def is_model_eligible(
    league: str,
    market: str,
    *,
    record_path: Path | None = None,
) -> Eligibility:
    """Read whether ``league`` + ``market`` may feed a recommendation.

    Args:
        league: ``nba`` or ``wnba``. Compared after trimming and lowercasing.
        market: Odds market key, for example ``player_points``.
        record_path: File to read. None uses :func:`resolve_record_path`.

    Returns:
        An :class:`Eligibility`. ``eligible`` is false when the file is
        missing, unreadable, or does not contain a well-formed true entry
        for this pair. This function does not raise for a bad file.
    """
    path = resolve_record_path() if record_path is None else record_path
    document, error = _load_document(path)
    if error is not None or document is None:
        return Eligibility(False, error or RECORD_UNREADABLE)

    league_key = _key(league)
    market_key = _key(market)
    if not league_key or league_key not in document:
        return Eligibility(False, UNKNOWN_LEAGUE)

    table = _market_table(document[league_key])
    if table is None:
        return Eligibility(False, RECORD_UNREADABLE)
    if not market_key or market_key not in table:
        return Eligibility(False, UNKNOWN_MARKET)
    return _decide_entry(table[market_key])


def gate_model_projection(
    league: str,
    market: str,
    *,
    projected_value: object = None,
    projected_minutes: object = None,
    line: object = None,
    record_path: Path | None = None,
) -> GatedProjection:
    """Copy a model number onto recommendation fields, or drop it.

    This is the choke point. Daily picks and event reads call it before
    a model number can be stored or passed into the blend. An ineligible
    market returns null projection fields even when ``projected_value``
    is a finite number.

    Args:
        league: League key. ``nba`` and ``wnba`` are separate records.
        market: Odds market key.
        projected_value: Raw model number for this metric. None when no
            model wrote one.
        projected_minutes: Raw minute number. Dropped when it is missing
            or negative. A bad minute value does not drop the stat.
        line: Betting line. ``edge`` is ``projected_value - line`` when
            both are finite.
        record_path: Optional record file. None uses the resolved path.

    Returns:
        The fields a recommendation may carry. ``model_gate`` is always set.
    """
    decision = is_model_eligible(league, market, record_path=record_path)
    if not decision.eligible:
        return GatedProjection(
            has_projection=False,
            projected_value=None,
            projected_minutes=None,
            edge=None,
            model_gate=decision.reason,
        )

    value = _finite_number(projected_value)
    if value is None:
        return GatedProjection(
            has_projection=False,
            projected_value=None,
            projected_minutes=None,
            edge=None,
            model_gate=decision.reason,
        )

    threshold = _finite_number(line)
    edge = None if threshold is None else value - threshold
    minutes = _finite_number(projected_minutes)
    if minutes is None or minutes < 0:
        minutes = None
    return GatedProjection(
        has_projection=True,
        projected_value=value,
        projected_minutes=minutes,
        edge=edge,
        model_gate=decision.reason,
    )


def _load_document(path: Path) -> tuple[dict | None, str | None]:
    """Return the parsed object and an error reason.

    The error reason is None when the top-level JSON value is an object.
    A missing path is not cached, so a file created later is seen.
    """
    try:
        if not path.is_file():
            return None, RECORD_MISSING
        stat = path.stat()
    except OSError:
        return None, RECORD_UNREADABLE

    key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    cached = _LOAD_CACHE.get(key)
    if cached is not None:
        return cached

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        loaded: tuple[dict | None, str | None] = (None, RECORD_UNREADABLE)
    else:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            loaded = (None, RECORD_UNREADABLE)
        else:
            if not isinstance(parsed, dict):
                loaded = (None, RECORD_UNREADABLE)
            else:
                loaded = (_lowercase_leagues(parsed), None)
    _LOAD_CACHE[key] = loaded
    return loaded


def _lowercase_leagues(document: dict) -> dict:
    """Copy league keys to stripped lowercase. A non-string key is dropped."""
    leagues: dict = {}
    for key, value in document.items():
        if isinstance(key, str):
            leagues[key.strip().lower()] = value
    return leagues


def _market_table(block: object) -> dict | None:
    """Copy market keys to stripped lowercase. None when ``block`` is not an object."""
    if not isinstance(block, dict):
        return None
    table: dict = {}
    for key, value in block.items():
        if isinstance(key, str):
            table[key.strip().lower()] = value
    return table


def _decide_entry(entry: object) -> Eligibility:
    """Turn one market object into an eligibility decision."""
    if not isinstance(entry, dict):
        return Eligibility(False, MALFORMED_ENTRY)
    if not _ENTRY_KEYS <= set(entry):
        return Eligibility(False, MALFORMED_ENTRY)

    eligible = entry.get("eligible")
    if not isinstance(eligible, bool):
        return Eligibility(False, MALFORMED_ENTRY)

    if eligible is False:
        if entry.get("evidence") is not None or entry.get("recorded_at") is not None:
            return Eligibility(False, MALFORMED_ENTRY)
        return Eligibility(False, NO_RECORDED_EDGE)

    evidence = _parse_evidence(entry.get("evidence"), entry.get("recorded_at"))
    if evidence is None:
        return Eligibility(False, MALFORMED_ENTRY)
    return Eligibility(
        True,
        ELIGIBLE_REASON,
        evidence=evidence,
        recorded_at=evidence.recorded_at,
    )


def _parse_evidence(raw: object, recorded_at: object) -> Evidence | None:
    """Parse a complete evidence block. None when any required field is bad."""
    if not isinstance(raw, dict) or not _EVIDENCE_KEYS <= set(raw):
        return None
    if not isinstance(recorded_at, str) or not recorded_at.strip():
        return None

    ticket_id = raw.get("ticket_id")
    if not isinstance(ticket_id, str) or not ticket_id.strip():
        return None

    hit_rate = _finite_number(raw.get("hit_rate"))
    roi = _finite_number(raw.get("roi"))
    if hit_rate is None or roi is None:
        return None

    n_dates = raw.get("n_dates")
    if isinstance(n_dates, bool) or not isinstance(n_dates, int) or n_dates < 1:
        return None

    ci = raw.get("ci")
    if not isinstance(ci, list) or len(ci) != 2:
        return None
    ci_low = _finite_number(ci[0])
    ci_high = _finite_number(ci[1])
    if ci_low is None or ci_high is None or ci_low > ci_high:
        return None

    return Evidence(
        ticket_id=ticket_id.strip(),
        hit_rate=hit_rate,
        roi=roi,
        ci_low=ci_low,
        ci_high=ci_high,
        n_dates=n_dates,
        recorded_at=recorded_at.strip(),
    )


def _finite_number(value: object) -> float | None:
    """A finite int or float. Booleans and other types are None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _key(value: object) -> str:
    """Strip and lowercase a league or market key. A non-string is empty."""
    if not isinstance(value, str):
        return ""
    return value.strip().lower()
