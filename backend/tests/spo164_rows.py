"""Synthetic rows for SPO-164. No real player is in this file.

The prop line is a small repeating number. The stat follows a box-score
column. Opening game-odds columns are set equal to the points stat on
purpose: they are a trap. The model is not allowed to use them.

Blocks, double-double, and triple-double have no line.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from app.ml.absence import ABSENCE_FEATURE_COLUMNS, OFFICIAL_COUNT_COLUMNS
from app.ml.baseline import headline_feature_names
from app.ml.labels import CATALOG_MARKETS, label_column_names
from app.ml.prop_lines import (
    prop_book_quotes_column,
    prop_line_column,
    prop_over_odds_column,
    prop_under_odds_column,
)

UNDER_MARKETS = ("player_threes", "player_steals")
NO_LINE_MARKETS = ("player_blocks", "player_double_double", "player_triple_double")
PRICE = -110

# (date, season, player count). Train dates are on or before 2026-01-15.
SCHEDULE: tuple[tuple[str, int, int], ...] = (
    ("2025-01-15", 2024, 20),
    ("2025-12-01", 2025, 20),
    ("2026-01-15", 2025, 20),
    ("2026-01-20", 2025, 10),
    ("2026-01-27", 2025, 10),
    ("2026-02-03", 2025, 10),
    ("2026-03-22", 2025, 10),
    ("2026-04-05", 2025, 10),
)


def build_rows() -> list[dict[str, object]]:
    """Return made-up player-games. Ids start at 900001."""
    rows: list[dict[str, object]] = []
    for date_text, season, count in SCHEDULE:
        played = date.fromisoformat(date_text)
        game_id = int(played.strftime("%Y%m%d"))
        for index in range(count):
            group = index % 2
            points = 20 if group == 0 else 30
            low = float(group)
            line_noise = float((index % 5) + 1)
            row: dict[str, object] = {name: 0 for name in headline_feature_names()}
            for name in ABSENCE_FEATURE_COLUMNS + OFFICIAL_COUNT_COLUMNS:
                row[name] = None
            row["player_injury_status"] = None
            row["is_starter"] = None
            row["league"] = "nba"
            row["season"] = season
            row["date"] = date_text
            row["bdl_game_id"] = game_id
            row["bdl_player_id"] = 900001 + index
            row["bdl_team_id"] = 1
            row["info_source"] = "pregame"
            row["season_type"] = "regular_season"
            row["as_of"] = f"{date_text}T00:00:00+00:00"
            row["tip_fallback"] = False
            row["is_home"] = bool(group)
            row["pts_last_5"] = points
            row["pts_last_10"] = points
            row["reb_last_5"] = points
            row["reb_last_10"] = points
            row["ast_last_5"] = points
            row["ast_last_10"] = points
            row["fg3m_last_5"] = low
            row["fg3m_last_10"] = low
            row["stl_last_5"] = low
            row["stl_last_10"] = low
            row["opening_spread_home"] = points
            row["opening_total"] = points
            row["team_implied_points"] = points
            row["opp_implied_points"] = points
            for market in CATALOG_MARKETS:
                row[prop_line_column(market)] = None
                row[prop_over_odds_column(market)] = None
                row[prop_under_odds_column(market)] = None
                row[f"y_{market}"] = 0
            row["y_player_points"] = points
            row["y_player_rebounds"] = points
            row["y_player_assists"] = points
            row["y_player_threes"] = low
            row["y_player_steals"] = low
            row["y_player_blocks"] = 1
            row["y_player_points_rebounds"] = points
            row["y_player_points_assists"] = points
            row["y_player_rebounds_assists"] = points
            row["y_player_points_rebounds_assists"] = points
            row["y_player_double_double"] = group
            row["y_player_triple_double"] = 0
            for market in CATALOG_MARKETS:
                if market in NO_LINE_MARKETS:
                    continue
                if market in UNDER_MARKETS:
                    row[prop_line_column(market)] = 3.5
                else:
                    row[prop_line_column(market)] = line_noise
                row[prop_over_odds_column(market)] = PRICE
                row[prop_under_odds_column(market)] = PRICE
                row[prop_book_quotes_column(market)] = json.dumps(
                    [{"line": row[prop_line_column(market)], "over": PRICE, "under": PRICE}],
                    separators=(",", ":"),
                )
            rows.append(row)
    return rows


def write_fixture(path: Path) -> None:
    """Write the JSON object ``load_dataset`` reads."""
    payload = {
        "synthetic": True,
        "note": "Made-up rows for SPO-164. Not real players.",
        "rows": build_rows(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")


def label_names_present(row: dict[str, object]) -> bool:
    return all(name in row for name in label_column_names())
