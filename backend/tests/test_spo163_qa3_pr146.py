"""Recheck for PR 146 at 72dc7f6. No network and no external API body.

The expected reopenable set is written out here. It is not read back from
``_REOPENABLE``, so emptying that set or adding every method fails.
"""

from __future__ import annotations

from app.ml.absence import _is_g_league, _unmatched_listed
from app.ml.load import OfficialReportRow
from app.services.injury_report_names import is_g_league
from tests.test_spo163_qa_pr146 import _MINUTE

# Methods whose stored id may change to a different player.
_OPEN = frozenset(
    {
        "unmatched",
        "unmatched_g_league",
        "ambiguous",
        "ambiguous_g_league",
        "exact_other_season",
    }
)
# A resolved method keeps its player. ``exact_other_season`` is open.
_CLOSED = frozenset(
    {
        None,
        "exact_team_season",
        "exact_season",
        "fuzzy_team",
        "surname_initial",
        "held",
    }
)


def test_may_replace_truth_table_names_the_reopenable_methods() -> None:
    """Null fills, the same id may change method, a clear is refused.

    A different id is allowed only for the five reopenable methods.
    ``exact_other_season`` is open, so 88001 may become 77011.
    """
    from app.services.injury_report_match import _REOPENABLE, _UPDATE_ROW, _may_replace

    assert _REOPENABLE == _OPEN
    assert _OPEN.isdisjoint(_CLOSED)
    for method in _OPEN | _CLOSED:
        assert _may_replace(None, method, 88001, "exact_team_season") is True
        assert _may_replace(None, method, None, "exact_team_season") is True
        assert _may_replace(88001, method, 88001, "exact_team_season") is True
        assert _may_replace(88001, method, None, "exact_team_season") is False
        assert _may_replace(88001, method, 77011, "exact_team_season") is (method in _OPEN)
    assert _may_replace(88001, "exact_other_season", 77011, "exact_team_season") is True
    assert _may_replace(88001, "ambiguous", 77011, "exact_team_season") is True
    assert "AND match_method IS NULL" in _UPDATE_ROW


def test_g_league_word_pattern_covers_the_edge_spellings() -> None:
    """One ASCII space or hyphen between whole words is G League.

    A double space, an underscore, a unicode dash, and ``BIG League``
    are not. ``None`` for both fields is not.
    """
    true_values = (
        ("G League", None),
        (None, "G-League"),
        ("g-league", None),
        ("G-League Two-Way", None),
        ("NBA G League", None),
        ("G League - Two-Way", "Injury"),
        ("(G League)", None),
    )
    false_values = (
        ("League", None),
        ("GLeague", None),
        ("gleague", None),
        ("BIG League", None),
        ("BIG-League", None),
        ("G  League", None),
        ("G_League", None),
        ("G\u2013League", None),
        ("G\u2011League", None),
        ("G\u00a0League", None),
        ("G - League", None),
        (None, None),
    )
    for reason, category in true_values:
        assert is_g_league(reason, category) is True, (reason, category)
    for reason, category in false_values:
        assert is_g_league(reason, category) is False, (reason, category)

    def line(reason: str | None) -> OfficialReportRow:
        return OfficialReportRow(
            "nba",
            _MINUTE,
            1,
            2,
            "Zzebrafi, Quinn",
            None,
            "Out",
            reason,
            None,
            False,
            False,
        )

    assert _unmatched_listed((line("G-League Two-Way"),)) == 0
    assert _unmatched_listed((line("NBA G League"),)) == 0
    assert _unmatched_listed((line("G  League"),)) == 1
    assert _unmatched_listed((line("BIG League"),)) == 1
    assert _unmatched_listed((line("League"),)) == 1
    assert _is_g_league(line("G-League")) is True
    assert _is_g_league(line("BIG-League")) is False
