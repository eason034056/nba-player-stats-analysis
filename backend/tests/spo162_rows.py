"""Hand-sized rows for the SPO-162 two-season retrain.

Six training rows are below the leaf size of 20, so the trees do not split.
A sum model predicts its training mean. A yes/no model predicts its training
rate. Points labels are 10, 10, 30, 30, 10, 30, so the mean is 20. The four
scored validation points labels are 10, 30, 10, 30, so the points MAE is 10.
The last-10 points value is 10, so the naive points MAE is also 10.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.ml.build_dataset import output_columns
from app.ml.features import FORM_STATS
from app.ml.labels import CATALOG_MARKETS

CUTOFF = "2026-01-15"
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "spo162"

# Train points labels, in row order. The mean is 20.
TRAIN_POINTS = (10, 10, 30, 30, 10, 30)
# Scored validation points labels. MAE from a prediction of 20 is 10.
VALIDATION_POINTS = (10, 30, 10, 30)
TRAIN_DOUBLE = (0, 1, 0, 1, 0, 1)
TRAIN_TRIPLE = (0, 0, 0, 0, 0, 1)
VALIDATION_DOUBLE = (0, 1, 0, 1)

CONSTANT_LABELS = {
    "player_rebounds": 4,
    "player_assists": 4,
    "player_threes": 1,
    "player_steals": 1,
    "player_blocks": 1,
    "player_points_rebounds": 14,
    "player_points_assists": 14,
    "player_rebounds_assists": 8,
    "player_points_rebounds_assists": 18,
}
LAST_10 = {
    "pts": 10,
    "reb": 4,
    "ast": 4,
    "fg3m": 1,
    "stl": 1,
    "blk": 1,
    "seconds_played": 1800,
}


def _base() -> dict[str, object]:
    row = {name: None for name in output_columns(True)}
    row.update(
        {
            "league": "nba",
            "bdl_team_id": 1,
            "season_type": "regular_season",
            "is_home": True,
            "info_source": "pregame",
            "tip_fallback": False,
            "n_prev_games": 10,
            "n_played_prev": 10,
            "dnp_last_10": 0,
            "dnp_last_10_window": 10,
            "days_rest": 2,
            "is_back_to_back": False,
            "opening_books": 0,
            "opening_spread_books": 0,
            "opening_total_books": 0,
        }
    )
    for stat, value in LAST_10.items():
        row[f"{stat}_last_5"] = value
        row[f"{stat}_last_10"] = value
    for market, value in CONSTANT_LABELS.items():
        row[f"y_{market}"] = value
    row["y_player_double_double"] = 0
    row["y_player_triple_double"] = 0
    row["prop_line_player_points"] = 19.5
    return row


def _row(
    *,
    season: int,
    game_date: str,
    game_id: int,
    player_id: int,
    points: int | None,
    double: int,
    triple: int,
    injury: bool,
    season_type: str = "regular_season",
) -> dict[str, object]:
    row = _base()
    row.update(
        {
            "season": season,
            "date": game_date,
            "bdl_game_id": game_id,
            "bdl_player_id": player_id,
            "season_type": season_type,
            "as_of": f"{game_date}T23:00:00+00:00",
            "y_player_points": points,
            "y_player_double_double": double,
            "y_player_triple_double": triple,
        }
    )
    if injury:
        row["team_missing_minutes"] = 12.0
        row["rot_out_n"] = 1
    return row


def strict_rows() -> list[dict[str, object]]:
    """Return the strict export, including rows the split must leave out."""
    specs = [
        (2024, "2024-11-01", 2401, 10, TRAIN_POINTS[0], TRAIN_DOUBLE[0], TRAIN_TRIPLE[0], True, "regular_season"),
        (2024, "2024-11-01", 2402, 10, TRAIN_POINTS[1], TRAIN_DOUBLE[1], TRAIN_TRIPLE[1], True, "regular_season"),
        (2024, "2024-12-01", 2403, 11, TRAIN_POINTS[2], TRAIN_DOUBLE[2], TRAIN_TRIPLE[2], True, "regular_season"),
        (2024, "2024-12-01", 2404, 11, TRAIN_POINTS[3], TRAIN_DOUBLE[3], TRAIN_TRIPLE[3], True, "regular_season"),
        (2025, "2026-01-15", 2505, 12, TRAIN_POINTS[4], TRAIN_DOUBLE[4], TRAIN_TRIPLE[4], False, "regular_season"),
        (2025, "2026-01-15", 2506, 12, TRAIN_POINTS[5], TRAIN_DOUBLE[5], TRAIN_TRIPLE[5], False, "regular_season"),
        (2025, "2026-01-16", 2507, 13, VALIDATION_POINTS[0], VALIDATION_DOUBLE[0], 0, True, "regular_season"),
        (2025, "2026-01-16", 2508, 13, VALIDATION_POINTS[1], VALIDATION_DOUBLE[1], 0, True, "regular_season"),
        (2025, "2026-02-01", 2509, 14, VALIDATION_POINTS[2], VALIDATION_DOUBLE[2], 0, False, "regular_season"),
        (2025, "2026-02-01", 2510, 14, VALIDATION_POINTS[3], VALIDATION_DOUBLE[3], 0, False, "regular_season"),
        (2025, "2026-02-02", 2511, 15, None, 0, 0, False, "regular_season"),
        (2023, "2023-12-01", 2301, 16, 10, 0, 0, False, "regular_season"),
        (2025, "2026-04-20", 2513, 17, 10, 0, 0, False, "playoffs"),
    ]
    rows = []
    for season, game_date, game_id, player_id, points, double, triple, injury, season_type in specs:
        rows.append(
            _row(
                season=season,
                game_date=game_date,
                game_id=game_id,
                player_id=player_id,
                points=points,
                double=double,
                triple=triple,
                injury=injury,
                season_type=season_type,
            )
        )
    return rows


def placeholder_rows() -> list[dict[str, object]]:
    """Same player-games as the strict file, with opening game odds filled in."""
    rows = []
    for source in strict_rows():
        row = dict(source)
        row["opening_spread_home"] = -4.0
        row["opening_total"] = 220.0
        row["team_implied_points"] = 112.0
        row["opp_implied_points"] = 108.0
        row["opening_books"] = 1
        row["opening_spread_books"] = 1
        row["opening_total_books"] = 1
        rows.append(row)
    return rows


def exclude_rows() -> list[dict[str, object]]:
    """Strict rows with prop lines cleared, as if every stamp was exactly T."""
    rows = []
    for source in strict_rows():
        row = dict(source)
        for market in CATALOG_MARKETS:
            row[f"prop_line_{market}"] = None
        rows.append(row)
    return rows


def injury_rows() -> list[dict[str, object]]:
    """Strict rows with an official injury value on every row."""
    rows = []
    for source in strict_rows():
        row = dict(source)
        row["team_missing_minutes"] = 40.0
        row["rot_out_n"] = 2
        row["player_injury_status"] = "Out"
        rows.append(row)
    return rows


def write_fixtures(directory: Path | None = None) -> Path:
    """Write the three JSON files and return the directory."""
    target = FIXTURE_DIR if directory is None else directory
    target.mkdir(parents=True, exist_ok=True)
    files = {
        "strict.json": strict_rows(),
        "placeholder.json": placeholder_rows(),
        "exclude.json": exclude_rows(),
        "injury.json": injury_rows(),
    }
    for name, rows in files.items():
        (target / name).write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    return target


def expected_points_mae() -> float:
    """Hand MAE when every scored row is predicted as the training mean 20."""
    errors = [abs(value - 20) for value in VALIDATION_POINTS]
    return sum(errors) / len(errors)


def expected_triple_double_rate() -> float:
    """Training share of triple-double labels equal to 1."""
    return sum(TRAIN_TRIPLE) / len(TRAIN_TRIPLE)


def catalog_is_complete() -> bool:
    """The constant labels plus points and the two yes/no markets cover the catalog."""
    named = set(CONSTANT_LABELS) | {"player_points", "player_double_double", "player_triple_double"}
    return named == set(CATALOG_MARKETS) and set(LAST_10) == set(FORM_STATS)
