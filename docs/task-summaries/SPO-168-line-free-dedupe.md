# SPO-168 — One line-free deny rule

- **Ticket:** SPO-168
- **Branch:** `feature/SPO-168-line-free-dedupe`
- **Base:** `dev` (`2b6cea3`, which contains #150 at `08acbe7` and #151 at `da939ef`)

## Summary

`multiseason.py` no longer has its own blocked-name list. Every check goes through `line_free.is_denied_feature` and `line_free.assert_line_free_features`. Those two names in `multiseason` are the same functions, not a second copy. `blocked_feature_names` only filters with the shared function. It has no tokens of its own.

The default feature list is still allowed. No current feature was newly denied, so the shared rule was not loosened.

Pick prices come from `prices_at_posted_line`. The median implied probability keeps the vig, and only books that posted the exact bet line are used. A line no book posted is skipped and counted as `unposted_line_skips` on that group and market. A season with no quote column is the same skip. The stored American price is not read. Quotes stay out of the feature matrix. `line_free` still denies `prop_book_quotes_*`.

Groups that receive the shared margin keep that margin's grid and `hit_grid_edge`. An empty validation set keeps margin 0 and sets `used_fallback` true. The model fit seed stays 168. The pick bootstrap uses 164, the same seed as the edge study. `last10_pregame` is true only when every component came from a `*_last_10` column.

A `regular_season` label has to sit inside that season's NBA.com regular-season window. A season before 2020 is ignored before that check.

## Changes

| Area | File | Change |
|---|---|---|
| Deny rule | `backend/app/ml/multiseason.py` | Deleted the local deny function, prefixes, and exact names. Callers use the shared functions. |
| Last-10 | `backend/app/ml/multiseason.py` | `mae_vs_last10` raises unless `last10_pregame` is true. The flag is true only when every component came from `*_last_10`. |
| Calendar | `backend/app/ml/multiseason.py` | Each season has an NBA.com regular-season window. A `regular_season` label outside it raises. Pre-2020 rows are ignored first. July 2021 still names the Finals. |
| Pick scores | `backend/app/ml/multiseason.py` | Prices use `prices_at_posted_line`. Unposted lines are counted. The shared margin's grid and `hit_grid_edge` are stored. Bootstrap seed is 164. |
| Docs | `docs/decisions/SPO-168/leakage_risk.md` | The trainer calls `assert_frame_season_span`. The regular-season windows and the pre-2020 ignore match the code. |
| Docs | `docs/task-summaries/SPO-168-multiseason-line-free.md` | The three run notes use `ML_DATABASE_URL=postgresql://<user>@localhost:<port>/<db>`. |
| Tests | `backend/tests/test_spo168_multiseason_line_free.py` | Same answer as `line_free`, July regular-season raise, pre-game flag, separate pick groups. |
| Tests | `backend/tests/test_spo168_qa_review.py` | Feature rejects are `LineFreeError`. An unshifted last-10 raises. |
| Tests | `backend/tests/test_spo168_qa2_review.py` | Earlier probes, edited where the code changed. |
| Tests | `backend/tests/test_pr153_qa.py` | Review probes. Gap assertions were updated where the fix changes the behavior. |

## Why

#150 and #151 each shipped a deny rule. The multi-season copy allowed `ClosingTotal`, `book_count`, `consensus_line`, and other names that the shared rule denies, and it denied `vigorous` because `vig` matched as a substring. One function removes that split. The line stays out of every training input. It is used only when a pick is selected and scored (`edge = prediction - line`).

## Tests

From `backend/`, with `DATABASE_URL=""`.

- First commit, SPO-168 and SPO-164 with an empty database URL: **124 passed.**
- This fix, same files plus `tests/test_pr153_qa.py`, empty database URL: **134 passed.**
- Ruff `--select E9,F63,F7,F82` on `app/ml/multiseason.py`, `tests/test_pr153_qa.py`, and the SPO-168 test modules. Clean.
- Full suite on throwaway PostgreSQL 16.15, bound to `127.0.0.1:5441` (not 5434). **2526 passed, 17 skipped, 4 xfailed, 0 failed.** `TestVpcIdConsole` did not fail in this run.

The default feature list was checked inside `test_union_deny_list_blocks_each_odds_like_name`: `blocked_feature_names(line_free_feature_names())` is empty. `is_denied_feature` in `multiseason` is the `line_free` function (`is`).

### Names checked through the multi-season path

Denied, same as `line_free`: `ClosingLine`, `CLOSINGLINE`, `Closingline`, `ClosingMinutes`, `ClosingTotal`, `closingSpread`, `openingSpread`, `n_books`, `books`, `book`, `book_count`, `over_price`, `consensus`, `consensus_line`, `alt_line`, `prop_foo`, `some_price`, `american_price`.

Allowed by the name check, same as `line_free`: `vigorous`, `vigorish`, `lineup`. `vigorous` is still rejected by the allow-list, so it cannot enter the matrix.

### QA probes that no longer apply as written

- `test_deny_list_is_not_the_pr150_union` expected the two rules to disagree. Replaced by `test_deny_list_matches_line_free`. The functions are one object.
- `test_unshifted_last10_is_still_scored_and_pick_groups_stay_apart` expected last-10 MAE 0 when the baseline equalled the actual. The MAE part now expects a raise. The pick-group part is unchanged: `{1, 3}`, then `{2}`, then `{4}`.
- `test_july_2021_is_accepted_and_the_bubble_skips_the_date_map` expected game 71 (`2021-07-20`, `regular_season`) in train. That row now raises. Game 70 (playoffs) stays in `excluded_not_regular`. The bubble rows are still ignored before the date map.
- `test_export_reads_ml_database_url_and_docs_use_the_placeholder` expected `DATABASE_URL=""` in the old task summary and the sentence "July, August, and September raise." Those strings are gone. The test now requires the localhost placeholder and requires those old strings to be absent.

Still applied as written: the league check, the gate that runs before the test is scored, the span check that reads the frame, and the empty `DATABASE_URL` CLI socket hook.

### Mutation check

Each guard was broken on purpose, the matching tests went red, and the code was restored. After the restore, those tests passed again (6 passed).

| Broken guard | Result |
|---|---|
| `mae_vs_last10` ignored a missing `last10_pregame` flag | 3 tests failed: `DID NOT RAISE` |
| The July 2021 `regular_season` raise was skipped | 2 tests failed: `DID NOT RAISE` |
| A local `is_denied_feature` returned false for `ClosingTotal` | 2 tests failed: the multi-season name was not the shared function |

### What the last-10 flag does not do

The flag is set by `prediction_records`. It does not recompute the window. The window is still `features_for_target`, which keeps games dated before the target. `test_mae_vs_last10_uses_a_window_that_excludes_the_current_game` still checks that: ten prior games of 10, a same-day 99, target 30, and `pts_last_10` is 10. A hand-built record without the flag raises, so an unshifted pair cannot be scored by accident.

### Pick scores

`attach_pick_scores` with no callable scores the placeholder group first, chooses the margin on rows whose fold is `validation`, and reuses that margin for real openers and playoff openers. Those receiving groups store the same grid and `hit_grid_edge`. `hit_grid_edge` is true when the margin is the low or high end of a grid with more than one point. Groups stay separate. The line is `evaluation_line`. Prices are the median implied probability from `book_quotes`, converted back to American odds, vig kept. `line_is_feature` stays false. `pick_metrics_computed` is true. `row_count` on the default path is unique player-games.

The model fit seed stays 168 so this study's fit is distinct. The bootstrap passed to `evaluate_edge_picks` is 164 (`edge_picks.DEFAULT_SEED`).

### QA probes edited on this fix

`backend/tests/test_pr153_qa.py` started from the review patch. These assertions described the old behavior, so they were changed:

| Probe | Old assertion | Now |
|---|---|---|
| `test_gap_june_2021_regular_season_still_trains` | 2020-10-22, 2021-05-17, 2021-06-15, and the June Finals dates enter a fold | Each of those `regular_season` labels raises |
| `test_gap_pre_2020_july_regular_season_aborts_the_split` | A 2019 row dated 2021-07-20 labeled `regular_season` raises | That row is ignored |
| `test_empty_validation_keeps_margin_zero_and_the_flag_differs` | `used_fallback` is false | `used_fallback` is true |
| `test_poisoned_test_outcomes_leave_the_chosen_margin_alone` | The real-opener grid is empty and `hit_grid_edge` is absent | The real-opener grid equals the placeholder grid, and `hit_grid_edge` is recorded |
| `test_gap_attach_pick_scores_ignores_book_quotes_and_skip_counts` | A stored price is a bet and there is no skip count | No quotes, and quotes on a different line, are skips (`unposted_line_skips` 1, `n_picks` 0) |

Margin tests pass quotes that post the evaluation line, because a stored American price is no longer a price. `test_game_71` still expects 2021-05-16 in train. That date is the last day of the 2020-21 regular season.

### Mutation check, this fix

Each guard was broken on purpose, the matching test went red, and the code was restored.

| Broken guard | Result |
|---|---|
| An unposted line fell back to the stored American price | `test_gap_attach_pick_scores_ignores_book_quotes_and_skip_counts` failed: `n_picks` was 1 |
| The regular-season window returned immediately | June dates and the July 2021 label did not raise (2 failed) |
| Empty validation left `used_fallback` false | `test_empty_validation_keeps_margin_zero_and_marks_fallback` failed |
| `last10_pregame` was a constant true | `test_last5_fallback_is_not_the_pregame_last10` did not raise |
| The pre-2020 ignore ran after the window check | A 2019 `regular_season` row raised `season 2019 has no regular-season window` |

After the restore, `tests/test_pr153_qa.py` and the last-10 flag test passed (11 passed).

## Follow-ups

None for this ticket. The shared deny rule was not loosened.

## Progress notes (for the docs PR)

SPO-168 follow-up: the multi-season trainer uses `line_free.is_denied_feature` only. Pick prices come from books that posted the exact line. An unposted line is skipped and counted. Each season's regular-season window is the NBA.com opener through the last regular-season date. A season before 2020 is ignored before that check. The line is not a training column.

## pstack steps that ran

- **architect.** Traced the deny rule, the allow-list, the split, MAE, and the edge scorer. Shape 1: `line_free.py` owns the deny rule and the allow-list; `multiseason` imports those functions and keeps the calendar, the split, the MAE flag, and the edge adapter. Shape 2: a multi-season wrapper that listed its own tokens. Shape 2 was rejected. One owner of the deny list. The pick price has one owner too: `prices_at_posted_line`. The multi-season path does not keep a second price rule.
- **principle-migrate-callers-then-delete-legacy-apis.** Callers in `multiseason.py` and the SPO-168 tests were switched to the shared functions in the same edit. The local function, prefixes, and exact-name set were deleted. No compatibility wrapper with its own tokens. Tests that still imported the names from `multiseason` get the shared objects. A bad feature raises `LineFreeError` (`not line-free`). Stored American columns are no longer a price fallback.
- **principle-prove-it-works.** Ran the feature on the legal synthetic rows and the review probes. Read `unposted_line_skips` and `n_picks` on a quote that posted 12.5 while the bet line was 10. Read `hit_grid_edge` and the copied grid on a poisoned real-opener group. Broke each new guard and read the red result, then restored and read green. Ruff on the edited modules was clean. The full-suite count is in Tests.
