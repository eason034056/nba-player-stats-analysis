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
| Docs | `docs/decisions/SPO-168/leakage_risk.md` | The three championship dates are listed. Other games on those nights are named as a limit of a date-only drop. |
| Tests | `backend/tests/test_pr153_qa2.py` | Review probes, then the least edits so they lock the new rule, plus one test that a semifinal stays while each final date drops two rows. |

`docs/decisions/SPO-164/` was not edited. `docs/progress.md` was not edited.

## Why

A Cup final does not count in the standings. A `regular_season` label on that date was still training or scoring because the date sits inside the NBA.com window. A pick that has no book at the exact line is not a priced pick. The study path was still keeping the stored American price in that case.

## Tests

The probe file was committed first, as written, and those 7 tests passed. This commit updates four of them and adds one.

From the repo root, `DATABASE_URL="" python3 -m pytest backend/tests/test_spo168*.py backend/tests/test_pr153_qa2.py`: **79 passed.**

Study and multi-season modules that share the price helper, same empty database URL: **102 passed** (`test_pr153_qa.py`, `test_pr153_qa2.py`, `test_spo168_multiseason_line_free.py`, `test_spo164_edge_vs_line.py`, `test_spo164_qa2.py`, `test_spo164_qa3.py`, `test_spo164_qa4.py`, `test_spo164_qa_pr150.py`).

Ruff `--select E9,F63,F7,F82` on `edge_vs_line.py`, `multiseason.py`, `spo164_rows.py`, and `test_pr153_qa2.py`. Clean.

Full backend suite on throwaway PostgreSQL 16, bound to `127.0.0.1:5441` (not 5434). **2584 passed, 17 skipped, 4 xfailed, 0 failed.** `TestVpcIdConsole` did not fail in this run. The real database study was not run.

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

### SPO-164 numbers

The committed files under `docs/decisions/SPO-164/` were not regenerated.

The synthetic fixture used to omit `prop_book_quotes_*` and let the study path treat the stored -110 as one implicit book. That is the frame behind skips 0, picks 20, and ROI 0.9091. Re-scoring that old frame with this rule would skip every pick, so those three numbers would move. `build_rows` now writes one book at the stored line and the stored price. A fresh synthetic run still prices -110, so those published totals would not move if the study were re-run on the updated fixture.

The real table was built from `book_quotes_at_t`, which writes a JSON string. An empty list was already an unposted skip. That table would move only if the private export has null quote cells. This ticket did not re-run it.

### Same-night games

The export row has no Cup competition type and no opponent. Every `regular_season` row on a championship date is dropped, not only the final. The recorded ESPN index has other regular-season games on 2024-12-17 and 2025-12-16. A row already labeled `cup_championship` still goes to `excluded_not_regular`.

### pstack steps

| Step | Result |
|---|---|
| `how`, before the edit | Traced both price paths and the cup calendar. The study path kept a stored price and raised on a list. The multi-season path skipped and accepted a list. Championship dates sit inside the windows. |
| prove-it-works | Unit tests above, four mutations, and the full suite on port 5441. |
| reflect | The date drop is wider than one game. The warning and the provenance counts make that visible. The line is still not a training input. |

## Follow-ups

A later export that stores the Cup stage, or the known championship game id, can drop the final without dropping the other games that night. 2023-12-09 has no recorded game id in this repo.

## Progress notes (for the docs PR)

SPO-168 follow-up: Cup championship dates are excluded from the line-free folds and counted. A missing quote is a skip on both scorers. PR is `feature/SPO-168-cup-and-price-rule` into `dev`.
