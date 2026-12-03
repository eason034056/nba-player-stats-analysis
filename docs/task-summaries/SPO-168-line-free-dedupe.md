# SPO-168 — One line-free deny rule

- **Ticket:** SPO-168
- **Branch:** `feature/SPO-168-line-free-dedupe`
- **Base:** `dev` (`2b6cea3`, which contains #150 at `08acbe7` and #151 at `da939ef`)

## Summary

`multiseason.py` no longer has its own blocked-name list. Every check goes through `line_free.is_denied_feature` and `line_free.assert_line_free_features`. Those two names in `multiseason` are the same functions, not a second copy. `blocked_feature_names` only filters with the shared function. It has no tokens of its own.

The default feature list is still allowed. No current feature was newly denied, so the shared rule was not loosened.

## Changes

| Area | File | Change |
|---|---|---|
| Deny rule | `backend/app/ml/multiseason.py` | Deleted the local deny function, prefixes, and exact names. Callers use the shared functions. |
| Last-10 | `backend/app/ml/multiseason.py` | `mae_vs_last10` raises unless a paired row sets `last10_pregame` to true. `prediction_records` sets that flag because `naive_last10` comes from the prior-window columns. |
| Calendar | `backend/app/ml/multiseason.py` | A `regular_season` row dated 2021-07-01 through 2021-07-31 raises. A playoff row on those dates is still excluded. |
| Pick scores | `backend/app/ml/multiseason.py` | `attach_pick_scores` calls `edge_picks.evaluate_edge_picks`. The margin is chosen on the placeholder group's validation rows and reused. The line is `evaluation_line` and is not a feature. |
| Docs | `docs/decisions/SPO-168/leakage_risk.md` | The trainer calls `assert_frame_season_span`. July 2021 is not a blanket raise. |
| Docs | `docs/task-summaries/SPO-168-multiseason-line-free.md` | The three run notes use `ML_DATABASE_URL=postgresql://<user>@localhost:<port>/<db>`. |
| Tests | `backend/tests/test_spo168_multiseason_line_free.py` | Same answer as `line_free`, July regular-season raise, pre-game flag, separate pick groups. |
| Tests | `backend/tests/test_spo168_qa_review.py` | Feature rejects are `LineFreeError`. An unshifted last-10 raises. |
| Tests | `backend/tests/test_spo168_qa2_review.py` | Earlier probes, edited where the code changed. |

## Why

#150 and #151 each shipped a deny rule. The multi-season copy allowed `ClosingTotal`, `book_count`, `consensus_line`, and other names that the shared rule denies, and it denied `vigorous` because `vig` matched as a substring. One function removes that split. The line stays out of every training input. It is used only when a pick is selected and scored (`edge = prediction - line`).

## Tests

From `backend/`, with `DATABASE_URL=""`.

- SPO-168 and SPO-164: `tests/test_spo168_multiseason_line_free.py`, `tests/test_spo168_qa_review.py`, `tests/test_spo168_qa2_review.py`, `tests/test_spo164_edge_vs_line.py`, `tests/test_spo164_qa2.py`, `tests/test_spo164_qa3.py`, `tests/test_spo164_qa_pr150.py`. **124 passed.**
- Ruff `--select E9,F63,F7,F82` on `app/ml/multiseason.py` and the three SPO-168 test modules. Clean.
- Full suite on throwaway PostgreSQL 16.15, bound to `127.0.0.1:5441` (not 5434). **2516 passed, 17 skipped, 4 xfailed, 0 failed.** `TestVpcIdConsole` did not fail in this run.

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

`attach_pick_scores` with no callable scores the placeholder group first, chooses the margin on rows whose fold is `validation`, and reuses that margin for real openers and playoff openers. Groups stay separate. There is no hit rate that mixes them. Prices are copied onto the prediction record after the matrix is built. They are not features. `line_is_feature` stays false. `pick_metrics_computed` is true. `row_count` on the default path is unique player-games.

## Follow-ups

None for this ticket. The shared deny rule was not loosened.

## Progress notes (for the docs PR)

SPO-168 follow-up: the multi-season trainer uses `line_free.is_denied_feature` only. Its private deny list is deleted. `mae_vs_last10` requires the shifted pre-game flag. A July 2021 `regular_season` row raises. `attach_pick_scores` calls `evaluate_edge_picks`. The line is not a training column.

## pstack steps that ran

- **architect.** Traced the deny rule, the allow-list, the split, MAE, and the edge scorer. Shape 1: `line_free.py` owns the deny rule and the allow-list; `multiseason` imports those functions and keeps the calendar, the split, the MAE flag, and the edge adapter. Shape 2: a multi-season wrapper that listed its own tokens. Shape 2 was rejected. One owner of the deny list.
- **principle-migrate-callers-then-delete-legacy-apis.** Callers in `multiseason.py` and the SPO-168 tests were switched to the shared functions in the same edit. The local function, prefixes, and exact-name set were deleted. No compatibility wrapper with its own tokens. Tests that still imported the names from `multiseason` get the shared objects. A bad feature raises `LineFreeError` (`not line-free`), not `MultiseasonError` (`blocked column`).
- **principle-prove-it-works.** Ran the feature on the legal synthetic rows through pytest (124 passed, including a fit). Read the identity `is_denied_feature is shared_is_denied_feature`. Broke each new guard and read the red result, then restored and read green (6 passed). Ruff on the edited modules was clean.
