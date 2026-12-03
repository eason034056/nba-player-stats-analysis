# SPO-168 — Multi-season line-free retrain: data and split

- **Ticket:** SPO-168
- **Branch:** `feature/SPO-168-multiseason-line-free`
- **Base:** `dev`

## Summary

The multi-season trainer reads 2020-21 through 2025-26 and refuses 2026-27. Features are box-score columns and injury columns. The betting line is not a training input. Train is 2020-21 through 2023-24. 2024-25 is the validation season, for hyperparameters and the pick margin only. 2025-26 is scored once. This PR writes predictions and MAE against the last-10 mean. It does not compute hit rate, ROI, or a confidence interval, and it does not open a database.

## The split

Option A was walk-forward: train on every season before S and score S, for 2023-24, 2024-25, and 2025-26.

Option B is the one in `docs/decisions/SPO-168/protocol.md`. Train 2020-21 through 2023-24. Use 2024-25 only to choose hyperparameters and the margin. Score 2025-26 once. Do not add 2024-25 back into the test fit.

B is the split because real regular-season openers exist on one range, 2026-01-27 through 2026-03-22. That range is inside 2025-26. Walk-forward would also publish pick scores for 2023-24 and 2024-25, and those lines are placeholders ("first seen by T"). The headline number would then be mostly placeholder lines. Scoring 2025-26 once keeps the test for the real openers.

Playoffs stay out, including the real openers on 2026-06-03 through 2026-06-13. The model is a regular-season model.

| Rows | Line | Use |
|---|---|---|
| 2020-21 through 2023-24 regular season, pregame | not scored | train |
| 2024-25 regular season, pregame | placeholder | validation only |
| 2025-26 regular season, 2026-01-27 through 2026-03-22 | real opener | primary pick test, once |
| 2025-26 regular season, other dates | placeholder | secondary, labelled |
| 2026-06-03 through 2026-06-13 | real opener | out of scope |
| 2026-27 | not read | raise |

## Changes

| Area | Files | Change |
|---|---|---|
| Read gate | `backend/app/ml/build_dataset.py` | `assert_multiseason_line_free_span` accepts 2020:2025 only. `export_dataset` does not call it. |
| Split and guard | `backend/app/ml/multiseason.py` | Season labels, the feature allow-list, the split, MAE, prediction records, the pending pick call site. |
| Trainer | `backend/app/ml/retrain_multiseason.py` | CLI. Reads a file. Writes predictions and provenance. No database argument. |
| Package note | `backend/app/ml/__init__.py` | Points at the new command. |
| Tests | `backend/tests/test_spo168_multiseason_line_free.py` | Synthetic rows only. |
| Decision | `docs/decisions/SPO-168/` | `protocol.md`, `leakage_risk.md`, `results.md`. |

## Why

The locked headline matrix still includes opening game odds. This trainer does not use that list. It uses the existing injury-arm columns and rejects anything else before the matrix is built. A prop line may be stored later as `evaluation_line` for the pick scorer. `line_is_feature` is false.

SPO-164 may define a deny-list on its own branch. This branch does not import it. After both merge, the two lists should become one list.

Injury columns for 2020-21 through 2023-24 wait on the backfill and the player-id match. The provenance reports the share of folded rows with an injury value. This PR does not measure that share on a real export. The real run waits.

## Tests

From `backend/`, `DATABASE_URL=""`. No database was opened.

`python3 -m pytest tests/test_spo168_multiseason_line_free.py tests/test_spo158_ml_baseline.py tests/test_spo162_retrain_two_seasons.py tests/test_spo138l_ml_absence.py::test_null_tip_t_is_the_midnight_used_for_the_injury_read -q`

**45 passed** in 11.18s. The SPO-168 file is 13 of those. The 2026 injury-clock test still assembles a 2026 row, because `export_dataset` does not call the new span gate.

The full backend suite was not run. `test_spo132b_optional_vpc.py::TestVpcIdConsole` (3 tests) fails the same way on a clean `origin/dev`. Those failures are not from this change.

On the synthetic fixture the points model predicts 10, the training mean. Validation MAE is 4 and the last-10 MAE on the same two rows is 1. The test fold scores one row: model MAE 10, last-10 MAE 2. The other test row has no last-10 and no last-5, so both means leave it out.

### Mutation checks

Each edit was restored. The suite was re-run and passed.

1. **2026-27 guard.** The season check in `split_multiseason` was forced false. `test_2026_27_rows_cannot_enter_any_fold` failed: `Failed: DID NOT RAISE MultiseasonError`.
2. **Line-free guard.** `line_free_matrix` stopped calling `assert_line_free_features`. `test_prop_and_odds_values_do_not_enter_the_matrix` failed: `Failed: DID NOT RAISE MultiseasonError` on a request that included `prop_line_player_points`.
3. **Paired MAE.** Rows with a missing last-10 were kept in the mean. `test_mae_vs_last10_uses_the_paired_rows_only` failed with `AssertionError` inside `mae_vs_last10`.

## pstack steps

**how.** A read-only pass over `backend/app/ml` mapped the current path. `build_dataset.assemble_dataset` writes one player-game row. T is tip minus 3 hours. The default export does not add prop lines. It does add opening game odds. `headline_feature_names` is 28 columns and includes those odds. `fit_baseline` refuses any other list. `fit_arm` fits a wider list with the same histogram gradient boosting family and drops a column that is missing on every training row. `naive_projection` is the last-10 mean, with last-5 as the fallback. `EXCLUDED_SEASON` is 2026 and the raise happens at fit time, not when the export is read. Real openers are encoded as 2026-01-27 through 2026-03-22. The June 2026 playoff window was only in the SPO-162 prose. Provenance masking for commands is `train_baseline.mask_command_string`. There is no SPO-164 symbol on `dev`.

**architect.** Two shapes. Shape 1 put the new split and a line-free flag inside `assemble_dataset` and `split_dataset`. That was rejected. `assemble_dataset(..., season_end=2026)` is how the injury clock is tested, and the 28-column lock is the production list. Shape 2 is the one that landed. `multiseason.py` owns the calendar, the allow-list, the split, the MAE, and the prediction records. `build_dataset.py` only gains the span check, and the exporter does not call it. `retrain_multiseason.py` is the file reader and the writer. The fit calls `fit_arm`. One training frame is shared by both score folds. The pick scorer is a parameter, not an import.

**prove-it-works.** The tests above were run, and the written JSON was read back. The password `s3cret` is absent from that JSON. The host `db.example.com` remains. `ran_against_database` is false. A patched `connect_readonly` and `asyncpg.connect` were not called. The three mutations went red, were restored, and the tests passed again. No real database was used.

## Follow-ups

- The real fit waits for the signal to run, and for injury rows from 2020-21 through 2023-24 to have matched player ids.
- After the pick evaluator lands, pass it to `attach_pick_scores`. Do not add a second hit-rate implementation.
- After both feature lists exist on `dev`, make them one list.
- Choose hyperparameters and the margin on 2024-25 only. If validation MAE loses to the last-10 mean, do not score 2025-26.

## Progress notes (for the docs PR)

SPO-168 adds the line-free multi-season split and a file-based trainer. The split is train 2020-21 through 2023-24, validate 2024-25, test 2025-26 once. 2026-27 raises. Pick hit rate and ROI are not computed yet. No real-database run in this PR.
