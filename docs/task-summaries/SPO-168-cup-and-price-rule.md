# SPO-168 — Cup finals and the missing-quote price rule

- **Ticket:** SPO-168
- **Branch:** `feature/SPO-168-cup-and-price-rule`
- **Base:** `dev` (`e1770da`, which contains #153 at `bb03a82`)

## Summary

NBA Cup championship dates are left out of the train, validation, and test folds even when the row says `regular_season`. The dates live in one constant, `NBA_CUP_CHAMPIONSHIP_DATES`: 2023-12-09, 2024-12-17, and 2025-12-16. Quarterfinals and semifinals are other dates and stay. Each dropped row is counted in provenance under `excluded_cup_championship_rows` and `excluded_cup_championship_by_date`.

A pick is priced only from a book that posted the exact line. A null cell, a blank cell, and a missing quote column are skips on the study path and the multi-season path. Both parse the cell with `edge_vs_line._quotes_from_cell`. A list cell is a quote list on both paths. An empty validation set reports grid `[0.0]` on both paths. A season with no quote columns logs one warning. The model seed stays 168. The pick bootstrap stays 164.

## Changes

| Area | File | Change |
|---|---|---|
| Calendar | `backend/app/ml/multiseason.py` | Championship dates are peeled out of `regular_season` before the folds. The count is in the split summary and at the top of provenance. |
| Price | `backend/app/ml/edge_vs_line.py` | A missing quote is an unposted skip. A list is parsed before the null test. |
| Price | `backend/app/ml/multiseason.py` | `_books_from_quotes` calls that same parser. The empty-validation grid is `[0.0]`. A season with no quote columns logs a warning. |
| Fixture | `backend/tests/spo164_rows.py` | Each lined market stores one book at the stored line and the stored price, so the synthetic study still prices those rows. |
| Docs | `docs/decisions/SPO-168/leakage_risk.md` | The three championship dates are listed. Each date had only the final, so the date key is safe for these seasons. |
| Tests | `backend/tests/test_pr153_qa2.py` | Review probes, then the least edits so they lock the new rule, plus one test that a semifinal stays while each final date drops two rows. |
| Tests | `backend/tests/test_pr155_qa.py` | Blank, empty, and null quotes, other knockout nights, and a quote column that is present but empty. |
| Fixture | `backend/tests/fixtures/spo164/dataset.json` | Regenerated from `build_rows()`. Each lined market has one book at the stored line and -110. |
| Metrics | `docs/decisions/SPO-164/synthetic_metrics.json` and the matching report and eligibility file | Rewritten so the documented command matches them. `code_version` stays `95516d0`. The real-results table was not edited. |
| Study filter | `backend/app/ml/edge_vs_line.py` | `_usable` drops the same championship dates. |

The real-results table in `docs/decisions/SPO-164/results.md` was not edited. The synthetic sentence about unposted skips was. `docs/progress.md` was not edited.

## Why

A Cup final does not count in the standings. A `regular_season` label on that date was still training or scoring because the date sits inside the NBA.com window. A pick that has no book at the exact line is not a priced pick. The study path was still keeping the stored American price in that case.

## Tests

The probe file was committed first, as written, and those 7 tests passed. This commit updates four of them and adds one.

From the repo root, `DATABASE_URL="" python3 -m pytest backend/tests/test_spo168*.py backend/tests/test_pr153_qa2.py`: **79 passed.**

Study and multi-season modules that share the price helper, same empty database URL: **102 passed** (`test_pr153_qa.py`, `test_pr153_qa2.py`, `test_spo168_multiseason_line_free.py`, `test_spo164_edge_vs_line.py`, `test_spo164_qa2.py`, `test_spo164_qa3.py`, `test_spo164_qa4.py`, `test_spo164_qa_pr150.py`).

Ruff `--select E9,F63,F7,F82` on `edge_vs_line.py`, `multiseason.py`, `spo164_rows.py`, and `test_pr153_qa2.py`. Clean.

QA follow-up, empty database URL, `backend/tests/test_spo168*.py`, `backend/tests/test_pr153_qa2.py`, `backend/tests/test_pr155_qa.py`, and `backend/tests/test_spo164_synthetic_repro.py`: **88 passed.**

The reproduction test ignores `python_version` and `library_version`. CI runs Python 3.11.18 and the committed file says 3.12.3. Picks, ROI, and skips still have to match.

Ruff `--select E9,F63,F7,F82` on `edge_vs_line.py`, `test_pr155_qa.py`, and `test_spo164_synthetic_repro.py`. Clean.

Full backend suite on throwaway PostgreSQL 16, bound to `127.0.0.1:5441` (not 5434). **2593 passed, 17 skipped, 4 xfailed, 0 failed.** `TestVpcIdConsole` did not fail in this run. The real database study was not run.

### Fixture drop counts

`test_semifinal_stays_while_each_cup_final_date_drops_two_rows` adds two player-rows on each championship date and one semifinal row on 2024-12-14. Provenance is:

| Date | Rows dropped |
|---|---|
| 2023-12-09 | 2 |
| 2024-12-17 | 2 |
| 2025-12-16 | 2 |

The semifinal lands in validation. The 2025-12-16 rows land in `excluded_cup_championship`.

### QA probes that no longer apply as written

- `test_gap_cup_final_labeled_regular_season_still_enters_the_fold` expected train, validation, and test. Those three dates are now `excluded_cup_championship`.
- `test_posted_json_quote_matches_the_study_and_a_null_cell_does_not` expected the study path to keep -200/180 for a null cell and a missing column, and to raise on a list. Both paths now return no price and a skip. A list prices the same as the JSON text.
- `test_a_season_with_no_quote_column_counts_every_skip_and_does_not_warn` expected silence. It now requires the warning. The skip total stays 40 and the pick total stays 0. `unposted_line_skips` is still not a top-level provenance key.
- `test_pick_bootstrap_uses_164_and_the_playoff_group_keeps_the_grid` expected the multi-season empty grid to be `[]`. Both grids are `[0.0]`. Seeds 168 and 164 are unchanged.

Windows, play-in raises, quarterfinals and semifinals, a `cup_championship` label, a posted JSON price, an off-line skip, and the shared grid object are unchanged.

### Mutation check

Each new guard was broken on purpose, the matching tests went red, and the code was restored.

| Broken guard | Result |
|---|---|
| A missing quote kept the stored price | `test_posted_json_quote_matches_the_study_and_a_null_cell_does_not` failed: `(-200.0, 180.0, 0)` |
| Championship dates were not peeled out | The gap test saw `train`. The drop-count test saw zeros. |
| The empty-validation grid stayed `[]` | `test_pick_bootstrap_uses_164_and_the_playoff_group_keeps_the_grid` failed: `[] == [0.0]` |
| The no-quote warning call was removed | The warning test failed: `assert []` |
| A blank quote string was parsed as JSON | `test_blank_quote_string_is_a_skip_on_the_study_path` and the PR 155 blank probe raised `EdgeStudyError` |
| `_usable` stopped dropping championship dates | `test_edge_study_drops_a_cup_final_labeled_regular_season` saw game ids `{1, 2, 3, 4}` |
| Quote columns were removed from `dataset.json` | `test_documented_command_reproduces_synthetic_metrics` failed: points `ci_high` was null |

### SPO-164 numbers

`dataset.json` had no quote column, so the documented command scored 0 picks and 20 skips on every lined market. It is regenerated from `build_rows()`: 110 rows, one book at the stored line and -110 on each lined market. The documented command now matches the rewritten synthetic files. `code_version` is still `95516d0`. The real-results table in `results.md` was not edited.

Numbers that moved:

| What | Before | After |
|---|---|---|
| Lined markets, walk-forward picks | 20 | 20 |
| Lined markets, walk-forward unposted skips | 0 | 0 |
| Points ROI in the JSON | `0.9090909090909092` | `0.909090909090909` |
| Blocks walk-forward unposted skips | 0 | 20 |
| Blocks real-opener subset unposted skips | 0 | 30 |
| Blocks validation-with-line unposted skips | 0 | 50 |
| Blocks picks | 0 | 0 |

The ROI change is the last binary digit. Four decimals are still 0.9091, which is the profit on a -110 winner. Blocks have no line and no quote, so the missing-quote rule counts those rows as skips. Double-double and triple-double stay at 0 picks and 0 skips. Every market stays ineligible.

The real table was built from `book_quotes_at_t`, which writes a JSON string. An empty list was already an unposted skip. That table would move only if the private export has null quote cells. This ticket did not re-run it.

### Championship dates

Basketball-Reference and ESPN show the Cup final was the only NBA game on 2023-12-09, 2024-12-17, and 2025-12-16. Events that share the UTC day are the previous US evening. Keying the drop on the date drops only the final for these three seasons. Quarterfinals and semifinals stay. A row already labeled `cup_championship` still goes to `excluded_not_regular`.

### Nits left as the probes lock them

- The JSON text `null` raises `EdgeStudyError`. The export writes `[]`, never that text. `test_pr155_qa.py` requires the raise.
- A bad quote on the multi-season path raises `EdgeStudyError`, the same error as the study path. The probe requires that.
- A quote column that exists but is blank still logs `no prop book quote columns`. The probe requires that phrase.

### pstack steps

| Step | Result |
|---|---|
| `how`, before the edit | Traced both price paths and the cup calendar. The study path kept a stored price and raised on a list. The multi-season path skipped and accepted a list. Championship dates sit inside the windows. |
| prove-it-works | Unit tests above, four mutations, and the full suite on port 5441. |
| reflect | The first write-up treated UTC events as other games that night. Public schedules show those dates had only the final, so the date key is safe for these three seasons. The line is still not a training input. |

## Follow-ups

None for the date key on these three seasons. A later season still needs its championship date added to `NBA_CUP_CHAMPIONSHIP_DATES`.

## Progress notes (for the docs PR)

SPO-168 follow-up: Cup championship dates are excluded from the line-free folds and counted. Each of those three dates had only the final. A missing quote is a skip on both scorers. The synthetic fixture was regenerated so the documented command matches the synthetic metrics. PR is `feature/SPO-168-cup-and-price-rule` into `dev`.
