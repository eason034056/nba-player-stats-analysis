# SPO-162 — Two-season retrain protocol

This run builds the comparison. It does not open a database. Real numbers stay in `results.md` under PENDING until someone runs the same CLI on a local export.

## Data flow

1. `asof.prediction_instant` sets T. T is tip minus `--hours-before-tip` (default 3 hours). A missing tip uses midnight America/New_York on `games.date` and does not subtract another 3 hours. The trainer does not recompute T. The export column `as_of` is T.
2. `build_dataset.assemble_dataset` writes one row per player-game. Form uses earlier games only. Opening game odds use `snapshot_at <= T`. The placeholder flag can also keep a game-odds opener stamped exactly at the real tip, and only when that flag is on. Official injury columns use the same T (`--absence-source reported`). Labels come from `prop_actuals`.
3. `fit_baseline` fits one histogram gradient boosting model per market on the locked 28 headline columns. It drops a column that is missing on every training row. A season of 2026 or later raises.
4. `fit_arm` calls `fit_baseline` when the column list is that headline list. Any other list uses the same hyperparameters and the same drop rule.
5. `date_cluster_bootstrap_delta` in `ablation_openers.py` is the paired interval. This study does not add a second bootstrap.
6. `retrain_two_seasons.py` adds the cutoff split, the five arms, and the opt-in prop-line columns. It does not open a database and it does not fit a second kind of model.

## Split

One cutoff, not a walk-forward. The default is `2026-01-15`. `--cutoff` overrides it.

- Train: season 2024, regular season, `info_source=pregame`, every date, plus season 2025, regular season, `info_source=pregame`, with `games.date` on or before the cutoff.
- Validation: season 2025, regular season, `info_source=pregame`, with `games.date` strictly after the cutoff.
- The latest training date is therefore strictly before the earliest validation date. A 2024-25 regular-season pregame row after the cutoff raises. An empty side raises.
- Season 2023 is ignored. Its games are already inside the last-10 columns.
- Playoffs and any row that is not `pregame` are counted and not used.
- Season 2026 (2026-27) raises if it is in the file. It is not dropped quietly. The check uses `assert_frame_allowed` from the injury ablation.

Why this cutoff: October through January 15 of 2025-26 is the thin start of the season, so those rows stay in train. Validation is the rest of the regular season, which is enough distinct game dates for a paired date-cluster bootstrap. A walk-forward would refit many windows and this protocol has no pre-registered way to pick among those windows.

The selection gate needs at least 8 distinct validation dates (`MIN_VALIDATION_DATES`). Fewer than 8 keeps the box-score arm even when an arm would otherwise win. The synthetic fixture has 2 dates, so it keeps the box-score arm.

## Pregame clock

Every feature still uses T = tip minus 3 hours, from `build_dataset --hours-before-tip 3`. Prop SQL does not compare `snapshot_at` with tip. The Python filter does, so a non-default hour count cannot drift from the rest of the row.

## Arms

All five are scored on one shared mask: every catalog label is present, and the last-10 (or last-5) naive exists for every sum market.

| Arm | Columns | Export |
|---|---|---|
| `box_score` | `is_home`, count columns, last-5 and last-10 form | Strict. No game odds, no prop line, no injury columns. |
| `injury` | Box-score columns plus official injury columns, including `player_injury_p_out` mapped from `player_injury_status` | Strict, `--absence-source reported`. |
| `odds` | Box-score columns, opening game odds, and `prop_line_<market>` | Strict, built with `--include-prop-lines`. |
| `both` | Injury columns plus opening game odds plus the prop lines | Strict, both of the above. |
| `both_placeholder` | The same columns as `both` | The export built with `--admit-placeholder-openers`. Prop lines stay on the strict filter. |

The two exports must be the same player-games. They may differ only on the opening game-odds columns. A difference anywhere else raises.

`prop_line_<market>` is built only from that market's snapshots. The trainers take one column list for every market, so a non-null line is visible to every market's model. This study does not add a per-market trainer. A column that is missing on every training row is dropped by the existing rule. When every extra column is missing, the arm calls `fit_baseline`. A list that is only the box-score subset calls `fit_arm`, so game odds are not added back.

## Prop lines

`--include-prop-lines` defaults off. Off does not query `player_prop_snapshots` and does not change `OUTPUT_COLUMNS`. On appends `prop_line_<market>` after the labels.

A prop snapshot is a feature only when `snapshot_at` is strictly before T. Exactly T is out. A tip stamp is out. There is no tolerance and no placeholder admission. The grade rule `snapshot_at <= T` is not used here.

The value is the median of the latest pre-T line per book. Later timestamp wins. The same kind rank as game odds breaks a tie (`opening`, then `live`, then `closing`). An unknown kind raises. A missing timestamp is out. A null line is not zero.

## Metrics

Sum markets: MAE, and pinball loss at 0.5. With no quantile model, pinball at 0.5 is half of MAE.

Double-double and triple-double: Brier. The naive value is the training positive rate.

Grade lines are not used. This study does not score a bet against a sportsbook line.

Coverage, per arm and per season (2024-25 and 2025-26 regular-season pregame rows, both sides of the cutoff):

- Injury share: any non-missing official injury value.
- Game-odds share: any non-missing opening spread, total, or implied points. A zero book count is not a game-odds value.
- Prop-line share: any non-null `prop_line_<market>` under the strict filter.

## Bootstrap

Paired date-cluster bootstrap from `ablation_openers.date_cluster_bootstrap_delta`. Rows that share a game date are one cluster. 5000 draws. Seed 162 for the models and for every interval. The same seed restarts the random generator on each call. The point is the full-sample mean of (left error minus right error). The 95% interval is the 2.5 and 97.5 percentiles (`numpy` linear). A negative number means the first arm has lower error. One cluster makes the interval equal the point.

Each arm is compared with the naive last-10 mean and with `box_score`. Extra pairs: odds vs injury, both vs injury, both vs odds, both_placeholder vs both.

## Recommendation rule

Written here before any real-database numbers.

Delta is arm error minus the reference. Negative means the arm is better.

- An arm beats a reference when every sum market's 95% CI ends below `-1e-9`, and neither binary market's CI starts above `1e-9`.
- Touching 0 is not a win. A gap smaller than `1e-9` is floating-point dust and is a tie.
- The arm must beat both the naive last-10 mean and `box_score`.
- Candidates, simpler first: `injury`, `odds`, `both`. A wider arm replaces the current winner only when it beats that winner on the same rule.
- `both_placeholder` is never the baseline. If it beats `both`, set `placeholder_gain_needs_ticket` and leave the flag off.
- `box_score` is always eligible. An arm whose extra columns were all dropped on the training rows is not eligible. Injury coverage of 0 on the scored rows makes `injury` and `both` ineligible. The odds arm is ineligible when scored rows have no game-odds value and no prop line.
- Codes: `keep_box_score`, `baseline_injury`, `baseline_odds`, `baseline_both`. Never `baseline_both_placeholder`.
- Fewer than 8 validation dates forces `keep_box_score`. `would_have_selected` still names the arm that cleared the intervals.

## Prop-line ticket rule

If the share of 2025-26 regular-season pregame rows (both sides of the cutoff, strict export) with any non-null prop line is below 0.20, a prop version of the SPO-161 placeholder flag is worth a ticket. This study does not add that flag.

## Hyperparameters

The histogram gradient boosting settings stay the ones in `fit_baseline`. Early stopping is off. `min_samples_leaf` is 20. There is no search. The validation rows are not used to pick a hyperparameter.

## What this file does not do

It does not change a production default. It does not evaluate 2026-27. It does not commit a Parquet file or a player-level row.
