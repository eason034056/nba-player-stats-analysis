# SPO-168 multi-season line-free protocol

This file is the split. It was written before any fit. The code that follows it does not open a database. Real hit rate and ROI stay out of this run.

## Decision

Use one holdout.

- Train on regular-season pregame rows from 2020-21, 2021-22, 2022-23, and 2023-24.
- Use 2024-25 only to choose hyperparameters and the pick margin `m`.
- Score 2025-26 once.
- Do not refit on 2024-25 before that test.
- Leave playoffs out of every fold.
- Raise if a row is from 2026-27.

The other plan was walk-forward by season: train on every season before S, and score S, for S in 2023-24, 2024-25, and 2025-26. That plan is not used.

## Why this split

Real prop openers exist on two date ranges, from the data owner on 2026-12-02.

- Regular season, 2026-01-27 through 2026-03-22.
- Playoffs, 2026-06-03 through 2026-06-13.

Every earlier prop stamp in this window is a placeholder. The vendor time is "first seen by T", which is tip minus 3 hours, not a real opener.

Walk-forward would publish a pick score for 2023-24 and 2024-25. Those seasons have no real openers. A combined hit rate would mostly be placeholder lines. The only regular-season dates with real openers are inside 2025-26. Scoring that season once keeps the test for those dates.

Leakage is the second reason. The test season is not used to pick a model, a hyperparameter, or `m`. Training dates end in June 2024. Validation starts in October 2024. The test starts in October 2025. Each training date is before the first date in the fold it scores.

Season drift is checked on 2024-25 with MAE against the last-10 mean. That check does not spend 2025-26. The trainer scores validation first. It scores the test in a second call only when the gate passes. The gate fails when every comparable sum market has a model MAE greater than the last-10 MAE. A tie does not fail it. A season label before 2020 is ignored before the date map, so the 2019-20 bubble does not abort the split. July 2021 maps to 2020-21 so the Finals row can be dropped as a playoff. Any other league than `nba` raises.

`m` chosen on 2024-25 is chosen on placeholder lines. The test report has to keep real-opener picks separate from placeholder picks. `m` is not tuned again on 2025-26.

## Which lines count

| Rows | Line | Use |
|---|---|---|
| 2020-21 through 2023-24, regular season, pregame | not scored | train |
| 2024-25, regular season, pregame, every date | placeholder, first seen by T | validation only |
| 2025-26, regular season, 2026-01-27 through 2026-03-22 | real opener | primary pick test, once |
| 2025-26, regular season, every other date | placeholder, first seen by T | secondary, labelled placeholder |
| 2025-26 playoffs, 2026-06-03 through 2026-06-13 | real opener | out of scope, not in a fold |
| 2026-27, season 2026, or a game on or after 2026-10-01 | not read | raise |

Playoffs stay out because the existing pregame model is a regular-season model. Playoff minutes are a different distribution, and the June window is about ten days. Mixing those games into the only real-opener score would mix two populations.

2019-20 is not a training season. The export may still use 2019-20 games inside a later row's last-10 columns. That is history for the feature, built under the existing prior-date rule. Those games are not rows in a fold.

## Features

The model sees box-score columns and injury columns. The list is `line_free_feature_names`. It is the existing injury-arm list: home flag, schedule counts, last-5 and last-10 means, absence shares, official injury counts, and `player_injury_p_out`.

A name reaches the matrix only when it is on that list. Opening game odds, `prop_line_<market>`, a raw line, a price, a vig, an implied probability, and a label are blocked even if they sit on the export row. The prop line may be copied later onto `evaluation_line` for the pick scorer. `line_is_feature` on that record is false.

The target is the actual stat, `y_<market>`. It is not built from the line.

T stays the export rule: tip minus 3 hours. This trainer does not build a second clock.

SPO-164, on a branch that is not merged, may keep a deny-list for the single-season split. This branch does not import that list. After both branches merge, the two lists should become one list. Until then a column is a feature only when this allow-list includes it.

## What this command writes

`python -m app.ml.retrain_multiseason` reads a Parquet or JSON export. It fits the locked histogram gradient boosting family, one model per market, on the training fold. It writes one prediction record per score row and market, and a provenance JSON.

The provenance reuses `mask_command_string` from the baseline trainer, which masks passwords before the text is stored.

MAE against the last-10 mean is computed on the rows where the label and the last-10 mean both exist. The last-10 mean falls back to last-5 when last-10 is missing. A row with both windows missing is left out of both means. The count of rows that used the last-5 fallback is stored on each fold and market. A combo market where one component uses last-10 and another falls back to last-5 is labeled `last5`, and its baseline sums each component's own window. When `naive_window` is `last5`, `naive_last10` holds that last-5 sum.

Hit rate, ROI, and date-cluster intervals are not computed. `attach_pick_scores` is the call site. With no evaluator passed in, it returns `status: pending`. After SPO-164 merges, pass that evaluator in. Do not add a second implementation here.

This command does not search hyperparameters. The 2024-25 predictions are there so a later run can choose hyperparameters and `m` on that season, then score 2025-26 once with the chosen settings. That later run is not this PR.

## Injury columns

Official injury rows for 2020-21 through 2023-24 are still being backfilled, and player ids are not matched yet. See `leakage_risk.md`. A column that is missing on every training row is dropped by the existing fit rule. The provenance records the injury share per season for the rows that entered a fold.
