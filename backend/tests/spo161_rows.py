"""Synthetic player-games for the SPO-161 opener ablation.

These rows are made up. They are not a real export and they are not written
into the repo as JSON or Parquet. ``python -m tests.spo161_rows /tmp/spo161``
writes the two JSON files the ablation CLI reads.
"""

from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

from app.ml.features import form_column_names
from app.ml.labels import CATALOG_MARKETS

PLAYER = 161001


def _odds_missing() -> dict[str, object]:
    return {
        "opening_spread_home": None,
        "opening_total": None,
        "team_implied_points": None,
        "opp_implied_points": None,
        "opening_books": 0,
        "opening_spread_books": 0,
        "opening_total_books": 0,
    }


def _odds_line(spread: float) -> dict[str, object]:
    total = 220.0
    return {
        "opening_spread_home": spread,
        "opening_total": total,
        "team_implied_points": total / 2 - spread / 2,
        "opp_implied_points": total / 2 + spread / 2,
        "opening_books": 1,
        "opening_spread_books": 1,
        "opening_total_books": 1,
    }


def _row(
    *,
    season: int,
    on: date,
    game_id: int,
    slot: int,
    points: int,
    odds: dict[str, object],
) -> dict[str, object]:
    row: dict[str, object] = {name: 1.0 for name in form_column_names()}
    row["pts_last_10"] = 25.0
    row["pts_last_5"] = 25.0
    row.update(
        {
            "league": "nba",
            "season": season,
            "date": on.isoformat(),
            "bdl_game_id": game_id,
            "bdl_player_id": PLAYER + slot,
            "bdl_team_id": 14,
            "season_type": "regular_season",
            "info_source": "pregame",
            "as_of": f"{on.isoformat()}T20:00:00+00:00",
            "is_home": True,
            "n_prev_games": 15,
            "n_played_prev": 12,
            "dnp_last_10": 1,
            "dnp_last_10_window": 10,
            "days_rest": 2,
            "is_back_to_back": False,
        }
    )
    for market in CATALOG_MARKETS:
        if market == "player_points":
            row[f"y_{market}"] = points
        elif market in ("player_double_double", "player_triple_double"):
            row[f"y_{market}"] = 1 if points >= 30 else 0
        else:
            row[f"y_{market}"] = 5
    row.update(odds)
    return row


def build_pair() -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Return ``(strict_rows, flag_on_rows)``.

    Training is 40 season-2024 rows, 20 at 10 points and 20 at 40. The strict
    file has no opening number on those rows. The flag-on file sets the home
    spread equal to the points, so a tree is allowed to split (20 rows on
    each side).

    Validation is 36 season-2025 rows. 20 of them gain that spread. 16 already
    have the same line on both files. Two season-2026 rows sit in both files
    and must be excluded from the score.
    """
    strict: list[dict[str, object]] = []
    flag_on: list[dict[str, object]] = []

    def add(season: int, on: date, game_id: int, slot: int, points: int, *, gain: bool) -> None:
        shared = _odds_line(-4.0)
        opened = _odds_line(float(points))
        strict.append(
            _row(
                season=season,
                on=on,
                game_id=game_id,
                slot=slot,
                points=points,
                odds=_odds_missing() if gain else shared,
            )
        )
        flag_on.append(
            _row(
                season=season,
                on=on,
                game_id=game_id,
                slot=slot,
                points=points,
                odds=opened if gain else shared,
            )
        )

    for index in range(10):
        on = date(2024, 11, 1) + timedelta(days=index)
        for slot, points in ((0, 10), (1, 10), (2, 40), (3, 40)):
            add(2024, on, 1611000 + index, slot, points, gain=True)
    for index in range(10):
        on = date(2025, 11, 1) + timedelta(days=index)
        points = 10 if index < 5 else 40
        for slot in (0, 1):
            add(2025, on, 1612000 + index, slot, points, gain=True)
    for index in range(8):
        on = date(2025, 12, 1) + timedelta(days=index)
        for slot, points in ((0, 10), (1, 40)):
            add(2025, on, 1613000 + index, slot, points, gain=False)
    for slot, points in ((0, 10), (1, 40)):
        add(2026, date(2026, 11, 1), 1614000, slot, points, gain=True)
    return strict, flag_on


def write_pair(directory: Path) -> tuple[Path, Path]:
    """Write the two JSON lists. Return their paths."""
    strict, flag_on = build_pair()
    directory.mkdir(parents=True, exist_ok=True)
    strict_path = directory / "strict.json"
    flag_path = directory / "flag_on.json"
    strict_path.write_text(json.dumps(strict), encoding="utf-8")
    flag_path.write_text(json.dumps(flag_on), encoding="utf-8")
    return strict_path, flag_path


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/spo161")
    strict_path, flag_path = write_pair(target)
    print(strict_path)
    print(flag_path)
