# SPO-168 — Last-5 fallback in the naive baseline

## Summary

The multi-season study stopped on every player with 5 to 9 earlier played games. Those rows have a last-5 mean and an empty last-10 mean. The written plan already uses the last-5 mean as the baseline in that case. The scorer now accepts that mean, but only when it is the shifted pre-game window: earlier played games only, the current game left out. A number that is not that window still stops the run.

Each prediction record names the window. `naive_window` is `last10`, `last5`, or null. The old `naive_last10` field still holds the number, including when that number is the last-5 mean. `last10_pregame` is still true only for a pure last-10 window.

Each fold and market now stores `last5_fallback_row_count` beside `row_count`.

The hand-built season numbers did not change. Validation points error is 4 against a last-10 error of 1. The one scored test row has error 10 against a last-10 error of 2.

## Changes

| Area | File | Change |
|---|---|---|
| Scorer | `backend/app/ml/multiseason.py` | Accept a shifted last-5 fallback. Reject any other paired baseline. Store `naive_window` and the window cells. Count last-5 rows in the provenance block. |
| Plan | `docs/decisions/SPO-168/protocol.md` | One sentence: the fallback count is stored on each fold and market. |
| Tests | `backend/tests/test_spo168_multiseason_line_free.py` | A shifted last-5 row is scored, its window is `last5`, and the fallback count is 1. A leaky last-5 number still raises. A row with both windows empty is left out of both means. |
| Notes | `docs/task-summaries/SPO-168-last5-baseline.md` | This note. |

## Why

Players with 5 to 9 earlier games show up in every real season. Stopping the run drops the study. Keeping the rows with no check would let a number that includes the current game into the baseline. The last-10 flag still means every component came from the last-10 columns. The new check does the same job for last-5: the stored number has to equal those shifted columns.

## Tests

From `backend`, with the database setting empty: the multi-season files, the edge files, and `tests/test_pr153_qa.py` — 153 passed. There is no `tests/test_pr153_qa2.py` in the tree.

Full backend suite on a throwaway local database at port 5441: 2570 passed, 14 skipped, 4 expected failures. The three console tests in `TestVpcIdConsole` were skipped here because the console program is not installed. On a clean `dev` checkout they fail when that program is installed. This change does not touch them.

Mutation: the last-5 shift check was replaced with "any row labeled last5 is accepted." `test_unshifted_last5_still_raises` failed with `DID NOT RAISE`. The check was restored. That test then passed.

## Follow-ups

- Re-run the real multi-season study on the read-only history copy. This change does not fill the pending real-data section.

## Progress notes (for the docs PR)

SPO-168 now scores a last-5 baseline when last-10 is empty, and only when that last-5 mean is the shifted pre-game window. Prediction records carry `naive_window` (`last10`, `last5`, or null). `naive_last10` holds that number either way. Provenance stores `last5_fallback_row_count` for each fold and market. Hand-built error numbers are unchanged. The real study has not been re-run.
