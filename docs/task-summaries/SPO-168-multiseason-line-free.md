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

From `backend/`. A command that needs the history database uses `ML_DATABASE_URL=postgresql://<user>@localhost:<port>/<db>`. No database was opened for these checks.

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

## QA fix round 1

One new commit on the same branch. No rebase and no force-push.

- `season_start_year` maps 2021-07-01 through 2021-07-31 to season 2020. A 2021-07-20 playoff row is then dropped as not regular season. 2022-07-04 still raises.
- A season integer before 2020 is copied into `ignored_before_window` before any date-to-season map. A 2019 row dated 2020-08 or 2020-10 is ignored.
- `is_denied_feature` is the case-folded union of this branch's deny list and the PR #150 list copied from `b612f163`. It also denies `closing_*`, `price`, and `Opening_Total`, and any name containing `odds`, `moneyline`, or `vig`. `home_score` stays denied. It is the final score of the current game, not a lagged stat.
- `split_multiseason` takes `league="nba"` and raises on any other league or a missing league value.
- `run_multiseason` calls `assert_frame_season_span` on the seasons in the frame. It scores validation, runs `validation_stop_gate`, and scores the test only when that gate does not fail. The gate fails when every comparable sum market is strictly worse than the last-10 mean. The legal fixture ties on most markets, so it still scores the test.
- `attach_pick_scores` returns one result per line class. Real openers and placeholder stamps are never passed to the evaluator together.
- Commands that need a database use `ML_DATABASE_URL=postgresql://<user>@localhost:<port>/<db>`. The no-database CLI test does not open a database.

QA tests edited, and why:

- `test_allow_lists_match_and_deny_rules_diverge` and `test_mixed_case_closing_price_and_suffix_odds_fail_at_the_allow_list`. They locked the old gap. The union now blocks those names with `blocked column`.
- `test_wnba_rows_use_the_nba_calendar_and_there_is_no_league_argument`. It kept a `wnba` row and asserted no league parameter. The split now raises.
- `test_export_span_gate_is_unwired_and_default_columns_are_unchanged`. It required the trainer to call the span helper on the constants. The trainer now checks the frame. `export_dataset` is still unwired.

`test_last10_pairs_the_same_rows_and_an_unshifted_value_survives` was left as written. `mae_vs_last10` still scores the number it is given. The shift is the export window in `features_for_target`. `test_mae_vs_last10_uses_a_window_that_excludes_the_current_game` fails if that window includes the current date.

### Tests this round

From `backend/`. A command that needs the history database uses `ML_DATABASE_URL=postgresql://<user>@localhost:<port>/<db>`.

- `tests/test_spo168_qa_review.py`: 44 passed.
- `tests/test_spo168_multiseason_line_free.py`: 19 passed.
- Those two plus `test_spo158_ml_baseline.py`, `test_spo162_retrain_two_seasons.py`, and the 2026 injury-clock test: 95 passed.

Full backend suite, `DATABASE_URL` set to a throwaway PostgreSQL 16 on `127.0.0.1:5441` (not 5434): **2346 passed, 17 skipped, 4 xfailed, 0 failed**. Ruff (`E9,F63,F7,F82`) and `compileall` were clean. `TestVpcIdConsole` did not fail in this run.

### Mutation checks this round

Each edit was restored, then the tests passed again.

1. **Unshifted last-10.** `features.py` kept same-day games in the window. `test_mae_vs_last10_uses_a_window_that_excludes_the_current_game` and `test_form_window_drops_the_same_day_game` failed: `assert 20.9 == 10.0`.
2. **Stop gate.** `validation_stop_gate` was forced not to fail. `test_failing_validation_gate_never_scores_the_test` failed: `assert False is True`.
3. **July 2021 map.** The July 2021 return was removed. `test_covid_2020_21_july_finals_are_excluded_not_fatal` failed: `2021-07-20 is outside an Oct-Jun NBA season`.
4. **Odds substring.** The `odds` word check was removed. `test_mixed_case_closing_price_and_suffix_odds_fail_at_the_allow_list[custom_odds]` failed: `assert False is True`.

### pstack steps this round

**how.** Re-read `season_start_year`, the split loop, `blocked_feature_names`, and `run_multiseason`. The July raise happened before the playoff filter. The span call used the constants 2020 and 2025. Validation and test were scored in one loop.

**architect.** Keep the calendar exception to July 2021 only. Drop pre-2020 by the season integer before the map, instead of extending the 2019-20 calendar through October. Deny by case-folded union in this module, without importing the unmerged branch. Score validation and test as two functions so the gate can skip the second call. Group pick scores by `line_class`.

**prove-it-works.** The QA file, the SPO-168 file, the related ML tests, and the full backend suite were run. The four mutations went red and were restored. The suite was run again and passed. No real history database was used.

## Progress notes (for the docs PR)

SPO-168 adds the line-free multi-season split and a file-based trainer. The split is train 2020-21 through 2023-24, validate 2024-25, test 2025-26 once. July 2021 belongs to 2020-21 so the Finals row can be dropped as a playoff. Seasons before 2020 are ignored before the date map. Only `nba` is accepted. The test is scored only after the validation gate. 2026-27 raises. Pick hit rate and ROI are not computed yet. No real-database run in this PR.
