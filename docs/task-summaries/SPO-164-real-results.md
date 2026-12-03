# SPO-164 — Real walk-forward results

- **Ticket:** SPO-164
- **Branch:** `feature/SPO-164-real-results`
- **Base:** `dev`

## Summary

The missed commit that records the fixture SHA, the vig sentence, and the empty held-out margin flag is now on top of current `dev`. The real-database section of `docs/decisions/SPO-164/results.md` replaces the pending note. No market is eligible. The synthetic fixture numbers are unchanged. This PR does update the `code_version` paragraph and `synthetic_metrics.json` `code_version` from `d88ddd9` to `95516d0`.

## Changes

| File | Change |
|---|---|
| `backend/app/ml/edge_vs_line.py` | From the missed commit. An empty held-out slice sets `margin_chosen` false and `hit_grid_edge` false. A missing residual SD still calls `choose_margin` on `(0,)`. |
| `backend/tests/test_spo164_qa4.py` | From the missed commit. Locks the held-out margin, the vig kept in the price, and the quote columns. |
| `backend/tests/test_spo164_edge_vs_line.py` | From the missed commit, plus one test that the real section replaced the pending note. |
| `docs/decisions/SPO-164/protocol.md` | From the missed commit. A fold scores only the chosen margin. The posted price keeps the book's vig. |
| `docs/decisions/SPO-164/results.md` | Real walk-forward table, fold margins, injury wording, and the threes split. The synthetic section stays. |
| `docs/decisions/SPO-164/synthetic_metrics.json` | From the missed commit. `code_version` moves from `d88ddd9` to `95516d0`. The fixture numbers are unchanged. |
| `docs/task-summaries/SPO-164-residual-vs-line.md` | From the missed commit only. This file holds the new notes. |

## Why

The squash merge of PR #150 contained the tree at `95516d0` and left out the following doc-and-flag commit. The real run was measured on that same tree, on a private read-only copy of the history database. Pick counts and ROI leave out rows whose median line no book posted, so they describe a selected subset. That drop is 32% of points_rebounds rows, 30% of points_assists, 21% of rebounds_assists, and 7.8% of points. The median of two books that disagree is often a whole number no book offered.

The margin is chosen only on real-opener-window training dates, 7 to 43 dates per fold, never on a test date. 49 of 63 market-folds land on the edge of the 0 / 0.5 / 1 sigma grid. The 63 leaves out blocks, which are marked E on all 7 folds. The held-out samples are small (median 80 picks). The result is that an edge was not demonstrated. It was not disproved. Changing the grid is out of scope here.

39,419 of 39,524 training rows have a non-null injury value, and 0 of 39,524 rows have a non-zero who-is-out value. `injury_report_missing` is non-zero on 105 of 39,524 training rows. `unmatched_listed_n` also varies. No injury effect is claimed.

Threes are expensive favorites. 252 picks, hit rate 60.7% [56.1%, 66.9%], ROI -2.2% [-10.0%, 7.5%], median taken-side price -165, break-even 62.3%. Overs hit 57.5% (ROI -7.4%). Unders hit 66.3% on 92 picks (ROI +6.9% [-6.2%, +19.0%], not significant).

An independent check reproduced every number: 0 cells differed on re-export, all 10 markets and 63 fold margins match, and no eligibility decision flips across 10 other seeds.

## Tests

From `backend/`. `DATABASE_URL=""` and `python3 -m pytest tests/test_spo164_*.py -q`: 71 passed, including `tests/test_spo164_qa4.py` and `tests/test_spo164_qa5_pr154.py`. Ruff `0.17.4` with `--select E9,F63,F7,F82` passed on the edited tests. No model file changed in these follow-up commits.

The full suite needs a throwaway database. The command is `DATABASE_URL=postgresql://<user>@localhost:<port>/<throwaway_db> python3 -m pytest` from `backend/`. Do not use the history-database port, and do not write a real password into this file. On a throwaway Postgres 16 the full suite was **2526 passed, 17 skipped, 4 xfailed, 0 failed**. The three `TestVpcIdConsole` tests did not fail on this run.

### Mutation check

The sentence `**No market is eligible.**` was changed to say every market is eligible. `test_real_results_replace_the_pending_section` failed, then passed after the original sentence was restored.

The injury sentence was then changed from 105 rows to 106. The same test failed on the 105 phrase, then passed after 105 was restored.

### Steps that actually ran

| Step | Ran |
|---|---|
| Cherry-pick `dcff1d2` onto current `origin/dev` | Yes. It applied cleanly. Author and committer are both eason034056. The old branch was not moved. |
| Write the real section from the aggregate, with the analyst edits | Yes. The synthetic section was left in place. The documented `--from-database` command was kept so the existing command test still parses. |
| Count the grid-edge marks in the fold table | Yes. Excluding blocks, the seven folds sum to 49 of 63. |
| Prove the eligibility sentence | Yes. The new test reads `results.md`. Breaking the sentence made that test fail. Restoring it is covered by the suite below. |
| SPO-164 tests with an empty database setting | Yes. 65 passed. |
| Ruff on the edited test | Yes. Passed. |
| Full backend suite on throwaway Postgres 16 | Yes. See the count above. |
| QA wording follow-up | Yes. Injury missing-report count is 105 of 39,524. The earlier-run paragraph keeps only points 2,999 to 250, assists folds 1 through 5 at margin 0, and combo markets having the largest unposted-line skips. Threes MAE is unrounded. The 49 of 63 count leaves out blocks. |
| QA patch `test_spo164_qa5_pr154.py` | Yes. Applied unchanged. 6 tests passed. |
| Prove the 105 count | Yes. Changing it to 106 made `test_real_results_replace_the_pending_section` fail. Restoring 105 is covered by the suite. |

## Follow-ups

- The 0 / 0.5 / 1 sigma grid is unchanged. A wider grid is a later study.
- Injury rows still do not have player ids. No injury effect is claimed.
- `data/model_eligibility.json` is not edited. No market is eligible.

## Progress notes (for the docs PR)

SPO-164's real walk-forward, on a private read-only copy of the history database, finds no eligible market. The margin is chosen only on real-opener-window training dates. Rows whose median line no book posted are left out of the pick counts. Threes clear the 52.4% hit-rate gate and miss the ROI gate because the taken prices are expensive favorites. The unrounded threes MAE is 1.1336 for the model and 1.1306 for the last-10 mean, so the model is slightly worse. The synthetic fixture numbers are unchanged. `code_version` in the note and in `synthetic_metrics.json` is `95516d0`, updated from `d88ddd9`.

## 測試函式的字面意思

- `test_real_results_replace_the_pending_section`：test 是測試。real results 是「真實結果」。replace the pending section 是「把原本寫著尚未有數字的那一節換掉」。這個函式沒有參數。它讀 `docs/decisions/SPO-164/results.md` 的全文，檢查「沒有真實數字」那句已經不在，並且「私人唯讀的歷史資料庫」「沒有任何市場合格」、排除列的欄名、會被排除的注數、7 到 43 個日期、傷病非零人數是 0、`injury_report_missing` 在 105 列不是 0、49/63 不含 blocks、三分球模型 MAE 1.1336 比 last-10 的 1.1306 稍差、先前 points 注數 2,999 變成 250、三分球中位價格 -165、獨立重跑 0 格不同，以及 points 那一列的 250 注與 24 個被排除的注，都還在文件裡。
- `nearest_grid_value`：nearest 是「最接近的」。grid value 是「格子上的一個值」。它從 `detail["grid"]` 裡挑出和選中 margin 距離最小的那一格，再斷言選中的 margin 等於那一格。右邊不再是 margin 自己。
