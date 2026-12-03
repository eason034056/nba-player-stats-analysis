# SPO-168 — Last-5 fallback in the naive baseline

## Summary

The multi-season study stopped on every player with 5 to 9 earlier played games. Those rows have a last-5 mean and an empty last-10 mean. The written plan already uses the last-5 mean as the baseline in that case. The scorer now accepts that mean, but only when it is the shifted pre-game window: earlier played games only, the current game left out. A number that is not that window still stops the run.

Each prediction record names the window. `naive_window` is `last10`, `last5`, or null. `naive_last10` holds the last-5 mean when `naive_window == "last5"`. `last10_pregame` is still true only for a pure last-10 window. A combo market where one component uses last-10 and another falls back to last-5 is labeled `last5`, and its baseline sums each component's own window.

Each fold and market now stores `last5_fallback_row_count` beside `row_count`.

The hand-built season numbers did not change. Validation points error is 4 against a last-10 error of 1. The one scored test row has error 10 against a last-10 error of 2.

## Changes

| Area | File | Change |
|---|---|---|
| Scorer | `backend/app/ml/multiseason.py` | Accept a shifted last-5 fallback. When last-10 columns are on the row, the stored number has to match their sum. Store `naive_window` and the window cells. Count last-5 rows in the provenance block. The stop text names the naive baseline. |
| Plan | `docs/decisions/SPO-168/protocol.md` | The fallback count is stored on each fold and market. A mixed combo is labeled `last5` and sums each component's own window. |
| Tests | `backend/tests/test_spo168_multiseason_line_free.py` | A shifted last-5 row is scored, its window is `last5`, and the fallback count is 1. A leaky last-5 number still raises. A row with both windows empty is left out of both means. Last-10 is checked before last-5. |
| Probes | `backend/tests/test_spo168_qa3_pr158.py` | Review probes. The probe that scored a last-5 number under a last-10 flag now expects a raise. The stamp helper also drops `python_version`, because the committed file says 3.12 and the test job runs 3.11. |
| Notes | `docs/task-summaries/SPO-168-last5-baseline.md` | This note. |

## Why

Players with 5 to 9 earlier games show up in every real season. Stopping the run drops the study. Keeping the rows with no check would let a number that includes the current game into the baseline. The last-10 flag still means every component came from the last-10 columns. When those columns are on the row, the stored number has to match their sum. Rows that do not carry the columns still use the flag alone, because the older tests build records that way. The last-5 check does the same job: the stored number has to equal those shifted columns.

## Tests

From `backend`, with the database setting empty: the multi-season files, the edge files, `tests/test_pr153_qa.py`, and `tests/test_spo168_qa3_pr158.py` — 182 passed. There is no `tests/test_pr153_qa2.py` in the tree.

Full backend suite on a throwaway local database at port 5441: 2593 passed, 17 skipped, 4 expected failures. The three console tests in `TestVpcIdConsole` are among the skips because the console program is not installed. On a clean `dev` checkout they fail when that program is installed. This change does not touch them.

Mutation: the last-5 shift check was replaced with "any row labeled last5 is accepted." `test_unshifted_last5_still_raises` failed with `DID NOT RAISE`. The check was restored. That test then passed.

A second mutation removed the last-10 recompute. `test_last10_flag_accepts_a_number_that_equals_last5` failed with `assert 'last10' is None`. The check was restored.

## Follow-ups

- Re-run the real multi-season study on the read-only history copy. This change does not fill the pending real-data section.

## Progress notes (for the docs PR)

SPO-168 now scores a last-5 baseline when last-10 is empty, and only when that last-5 mean is the shifted pre-game window. `naive_last10` holds the last-5 mean when `naive_window` is `last5`. A combo that mixes the two windows is labeled `last5` and sums each component's own window. A last-10 flag whose stored number does not match the last-10 columns is rejected when those columns are on the row. Provenance stores `last5_fallback_row_count` for each fold and market. Hand-built error numbers are unchanged. The real study has not been re-run.
