"""Aggregate locks for the SPO-164 real-results note.

These checks read the decision note and the protocol. They do not open a
database and they do not name a player, a game, or a quote row.
"""

from __future__ import annotations

import re
from pathlib import Path

_DOCS = Path(__file__).resolve().parents[2] / "docs"
_RESULTS = _DOCS / "decisions" / "SPO-164" / "results.md"
_PROTOCOL = _DOCS / "decisions" / "SPO-164" / "protocol.md"
_SUMMARY = _DOCS / "task-summaries" / "SPO-164-real-results.md"

# Published walk-forward rows. Counts are market totals.
_ROWS = {
    "points": (250, 37, "52.0% [46.2%, 59.5%]", "-3.6% [-14.3%, 10.3%]", 387, 24),
    "rebounds": (944, 35, "49.9% [46.8%, 52.8%]", "-8.4% [-14.6%, -2.6%]", 244, 40),
    "assists": (2849, 41, "52.5% [50.6%, 54.5%]", "-5.6% [-9.2%, -1.9%]", 211, 111),
    "points_rebounds": (58, 28, "62.1% [50.0%, 75.0%]", "16.2% [-7.4%, 40.3%]", 1451, 28),
    "points_assists": (622, 39, "48.9% [44.7%, 52.4%]", "-8.8% [-16.7%, -2.3%]", 1114, 314),
    "rebounds_assists": (825, 37, "52.8% [50.3%, 55.7%]", "-2.2% [-7.2%, 3.1%]", 781, 113),
    "points_rebounds_assists": (147, 35, "49.7% [43.2%, 59.1%]", "-8.4% [-20.4%, 9.0%]", 832, 31),
    "threes": (252, 32, "60.7% [56.1%, 66.9%]", "-2.2% [-10.0%, 7.5%]", 83, 1),
    "steals": (745, 33, "55.3% [51.8%, 58.6%]", "-15.7% [-21.2%, -10.5%]", 84, 6),
    "blocks": (0, 0, "n/a", "n/a", 0, 0),
}

# Lined rows in the walk-forward pool, used only to check the printed shares.
_CANDIDATES = {
    "points_rebounds": 4487,
    "points_assists": 3747,
    "rebounds_assists": 3657,
    "points": 4977,
}


def _results() -> str:
    return _RESULTS.read_text()


def test_real_table_keeps_every_market_ineligible() -> None:
    """Each published row is the aggregate total, and the eligible cell is no."""
    text = _results()
    assert "**No market is eligible.**" in text
    assert "an edge was not demonstrated" in text
    assert "It was not disproved." in text
    for market, (picks, dates, hit, roi, skipped, would_be) in _ROWS.items():
        row = f"| {market} | {picks} | {dates} | {hit} | {roi} | {skipped} | {would_be} |"
        matched = [line for line in text.splitlines() if line.startswith(f"| {market} |")]
        assert len(matched) == 1
        assert matched[0].startswith(row)
        assert matched[0].rstrip().endswith("| no |")
    assert re.search(r"\| yes \|", text) is None


def test_selected_subset_shares_match_the_skip_counts() -> None:
    """The printed percents are the skip count divided by lined candidate rows."""
    text = _results()
    shares = {
        "points_rebounds": (32, 0),
        "points_assists": (30, 0),
        "rebounds_assists": (21, 0),
        "points": (7.8, 1),
    }
    for market, (printed, digits) in shares.items():
        skipped = _ROWS[market][4]
        share = round(100 * skipped / _CANDIDATES[market], digits)
        assert share == printed
    assert "32% of points_rebounds" in text
    assert "30% of points_assists" in text
    assert "21% of rebounds_assists" in text
    assert "7.8% of points" in text


def test_threes_break_even_is_the_minus_165_price() -> None:
    """-165 converts as 165/265. One decimal of that fraction is 62.3%."""
    assert round(165 / 265, 4) == 0.6226
    assert round(100 * 165 / 265, 1) == 62.3
    text = _results()
    assert "median taken-side price is -165" in text
    assert "break-even hit rate at that price is 62.3%" in text
    assert "Overs hit 57.5% (ROI -7.4%)" in text
    assert "Unders hit 66.3% on 92 picks (ROI +6.9% [-6.2%, +19.0%], not significant)" in text
    assert "so threes stay ineligible" in text


def test_margin_window_and_injury_counts_stay_aggregate() -> None:
    """The margin sample and the injury count are pool totals, not a player row."""
    text = _results()
    assert "7 to 43 dates per fold" in text
    assert "49 of 63 market-folds" in text
    assert "0 of 39,524 rows have a non-zero who-is-out value" in text
    assert "39,419 of 39,524 training rows have a non-null injury value" in text
    assert "No injury effect is claimed." in text
    assert "`code_version` is `95516d0`" in text
    assert "d88ddd9" not in text


def test_results_note_has_no_player_or_game_identifier() -> None:
    """A 6-digit token or a player key in the decision note is not aggregate."""
    text = _results()
    assert re.search(r"(?<![\d-])\d{6,}(?!\d)", text) is None
    for key in ("player_id", "display_name", "game_id", "bdl_player_id"):
        assert key not in text
    summary = _SUMMARY.read_text()
    for key in ("player_id", "display_name", "game_id", "bdl_player_id"):
        assert key not in summary


def test_pricing_section_names_the_no_vig_refusal() -> None:
    """The price section has to say the vig stays in, not merely contain the letters."""
    text = _PROTOCOL.read_text()
    start = text.index("## Prices in the export")
    section = text[start:text.index("## What this file does not do")]
    assert "Those probabilities still include the book's vig." in section
    assert "This is not a no-vig price." in section
    assert "Two sides at `-110` stay `-110`." in section
