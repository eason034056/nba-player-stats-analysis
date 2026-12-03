# SPO-164 — Edge versus the prop line

- **Ticket:** SPO-164
- **Branch:** `feature/SPO-164-residual-vs-line`
- **Base:** `dev`

The branch slug still says residual. The method is edge versus the line. The branch was not renamed.

## Design (written before the numbers)

The protocol in `docs/decisions/SPO-164/protocol.md` was written before the fixture command. The owner ruled on 2026-12-03 that the line is not a training input and that `actual - line` is not the target. The target is the actual stat. Features are box score and injury only. The edge `prediction - line` is used only to choose and score a pick.

**Types**

- `EdgeFit`: `models` (one regressor per sum market, or `None`), `feature_names` (the allow-list), `features_actually_fit` (columns that were not all missing on the training rows).
- Prediction frame, the contract another study calls: `game_date`, `prediction`, `line`, `actual`, `over_price`, `under_price`.
- `train_mask`: one boolean per row in the current order. `True` chooses `m` and is not scored. `False` is scored. Passing `margin` skips the choice. Passing both scores only the `False` rows at that frozen margin. Passing neither raises.

**Split**

Regime (a) is `split_two_seasons` with cutoff `2026-01-15`, plus `league == "nba"` on the whole frame. Regime (b) is a weekly walk-forward inside `2026-01-27` through `2026-03-22`. There is no multi-season split and no training on a season before 2024. SPO-168 owns the 2020-21+ dataset.

## Data flow

Written in the protocol before the fixture numbers. `build_dataset` can export the line and the two side prices with `snapshot_at <= T`. `fit_edge_models` calls `assert_line_free_features` and fits `HistGradientBoostingRegressor` on `y_<market>`. `prediction_table` builds the contract frame. `evaluate_edge_picks` chooses `m` and scores. This command does not open a database.

## Blast radius

| Caller | What it does with the change |
|---|---|
| `output_columns` / `assemble_dataset` / `frame_from_rows` / `export_dataset` | `--include-prop-prices` defaults off and requires `--include-prop-lines`. Default column list stays `OUTPUT_COLUMNS`. |
| `PROP_SNAPSHOT_SQL` | Unchanged. Price SQL is a second string used only when the price flag is on. |
| `median_prop_line_at_t` / `median_prop_prices_at_t` | Unchanged. Still the median line and the median of raw American odds. Not called by services, routes, or daily picks. |
| `split_two_seasons` | Still the SPO-162 cutoff. A non-`nba` league now raises. |
| `train_baseline.py`, `ablation_injury.py`, `baseline.py` | Not edited. This study does not call `headline_feature_names` or `fit_arm`. |
| `data/model_eligibility.json`, `docs/progress.md` | Not edited. |

## Summary

`python -m app.ml.edge_vs_line` fits a stat model that never sees the prop line, then bets over or under when `prediction - line` clears a margin. That margin is chosen per market on the later training dates, in units of that market's training residual SD, and the test week is scored after a refit. A pick's price comes from books that posted that exact line. Hit rate, ROI, date-clustered intervals, and the eligibility candidate are one reusable function. The feature allow-list is one function, `line_free_feature_names`. The checked-in numbers are a synthetic fixture. Every market is ineligible. No real-database metric is in this change.

## Changes

| Area | Files | Change |
|---|---|---|
| Feature guard | `backend/app/ml/line_free.py` | Allow-list and `assert_line_free_features`. |
| Pick evaluator | `backend/app/ml/edge_picks.py` | Margin, hit rate, ROI, date-clustered intervals, eligibility candidate. |
| Study | `backend/app/ml/edge_vs_line.py` | SPO-162 split plus weekly walk-forward. No database. |
| Prices | `backend/app/ml/prop_lines.py`, `backend/app/ml/build_dataset.py` | Opt-in side prices, same clock as the line. `prices_at_posted_line` is new and is the study's price. `median_prop_prices_at_t` is unchanged. Default columns unchanged. |
| League | `backend/app/ml/retrain_two_seasons.py` | `split_two_seasons` requires `league == "nba"`. |
| Fixture | `backend/tests/fixtures/spo164/dataset.json`, `backend/tests/spo164_rows.py` | Made-up rows. Player ids start at 900001. |
| Tests | `backend/tests/test_spo164_edge_vs_line.py` | Guard, leak correlation, train-only margin, walk-forward dates, clustered bootstrap, eligibility, Holm, league, price clock. |
| Docs | `docs/decisions/SPO-164/` | Protocol, leakage, synthetic result, PENDING real-database commands. |

## Why

SPO-162's both-arm correlation with the line was 0.986, so a model that can see the line mostly copies it. Judging that copy by MAE does not say whether the prediction beats the line as a bet. Taking the line out of the matrix, and scoring only the over/under edge, separates those two questions. The evaluator and the guard are importable so SPO-168 can call them after both branches merge, without copying the rules and without this branch growing a second split.

## Tests

From `backend/`. The SPO-164 files do not open a database, so they were run with `DATABASE_URL=""`, which skips database tests: `tests/test_spo164_qa4.py` 9 passed, `tests/test_spo164_qa3.py` 9 passed, `tests/test_spo164_qa2.py` 9 passed, `tests/test_spo164_qa_pr150.py` 15 passed, `tests/test_spo164_edge_vs_line.py` 22 passed (64 in `tests/test_spo164_*.py`). The default-column check reads `backend/tests/fixtures/spo164_base_dev_columns.json`. That file is the column tuple and the line SQL from commit `19b7725`. The test does not call git and does not use the network.

The full suite needs a throwaway database. The command is `DATABASE_URL=postgresql://<user>@localhost:<port>/<throwaway_db> python3 -m pytest` from `backend/`. Do not use port 5434, and do not write a real password into this file. An empty `DATABASE_URL` skips database tests and makes the SPO-160 CLI tests dial port 5432. On a throwaway Postgres 16 the full suite was **2347 passed, 17 skipped, 4 xfailed, 0 failed**. Ruff `0.17.4` with `--select E9,F63,F7,F82` passed on the edited modules.

### Mutation checks

Each edit was restored before the suite above.

| Guard | Edit | Result |
|---|---|---|
| Walk-forward train date is strictly before the test week | `value < test_start` changed to `value <= test_start` | `test_walk_forward_train_dates_stay_before_the_test_week` failed: `EdgeStudyError` max train `2026-02-03` and min test `2026-02-03` |
| Hit-rate interval must start above 0.524 | `>` changed to `>=` | `market_is_eligible(0.524, 0.01, 30, 200)` returned `True` |
| MAE uses only rows with a finite line | the `np.isfinite(lines)` term was removed from `comparison_mae` | `test_prediction_mae_ignores_unlined_rows_with_small_errors` failed: `mae_rows` was 4, not 2 |
| Default columns match the vendored base text | one column name in `spo164_base_dev_columns.json` was changed | `test_default_columns_and_line_sql_match_base_dev` failed on the column tuple, then passed again after the name was restored |
| A stored injury zero counts, and the missing-report flag does not | coverage went back to counting only non-zero values, and `injury_report_missing` counted again | `test_injury_coverage_should_count_a_stored_zero_and_not_the_missing_flag` failed, then passed after the count was restored |
| A documented edge command passes exactly one origin flag | `--from-database` was removed from the real-run command in `results.md` | `test_every_documented_cli_command_passes_one_origin_flag` failed on `results.md`, then passed after the flag was restored |
| The margin is chosen on the later dates, not the fit dates | `selection_dates` was filled from the early fit dates | `test_walk_forward_margin_dates_exclude_the_test_week_and_the_fit_dates` failed, then passed after the held-out dates were restored |
| A price uses only books that posted the bet line | the line filter was removed, so every book was included | `test_posted_line_price_uses_probability_and_skips_a_line_nobody_posted` and `test_prediction_table_drops_a_line_no_book_posted` failed, then passed after the filter was restored |
| An empty held-out slice does not mark a grid edge | `hit_grid_edge` on that early return was set to true | `test_empty_held_out_does_not_mark_a_grid_edge` failed (`assert True is False`), then passed after the flag was restored to false |

### CLI fixture summary

This command reads the fixture file and does not open a database. `DATABASE_URL=""` here is not the full-suite command.

```
DATABASE_URL="" python -m app.ml.edge_vs_line \
  --dataset tests/fixtures/spo164/dataset.json \
  --synthetic \
  --bootstrap-draws 2000 \
  --seed 164 \
  --out ../docs/decisions/SPO-164/synthetic_metrics.json \
  --report ../docs/decisions/SPO-164/synthetic_report.md \
  --eligibility-out ../docs/decisions/SPO-164/synthetic_eligibility.json
```

`synthetic edge study wrote synthetic_metrics.json. Eligible markets: none.`

Points walk-forward: hit rate 1.0000, ROI 0.9091, correlation with the line 0.0000, always-over also 1, 20 picks, 2 dates, eligible false. Threes: model and always-under 1, always-over 0, correlation null. Blocks: 0 picks. Injury coverage 0 of 60. The JSON has no player id and no database URL. These rows are not a betting result. The toy line sits far below the points stat, so always-over wins those bets too.

### Steps that actually ran

| Step | Ran |
|---|---|
| Read the split, prop clock, and trainers, then write the protocol data flow before any result | Yes |
| Sketch the prediction-frame contract and `EdgeFit` in the protocol, then implement | Yes |
| Fixture command end to end, summary pasted above | Yes |
| Blast-radius table | Yes, this file |
| Mutation of two guards, then restore | Yes |
| Full backend suite | Yes, on a throwaway Postgres. 2347 passed, 17 skipped, 4 xfailed, 0 failed. The documented command uses a placeholder host, not a real password |

## 每個函式的字面意思與用法

以下用函式名稱的英文字面來說明它做什麼、為什麼叫這個名字、呼叫時要傳什麼。私有函式（名稱以 `_` 開頭）只給同檔案使用。

### `line_free.py`：線被擋在特徵外面

- `LineFreeError`：line-free 是「不含盤口線」。Error 是錯誤。特徵名單不乾淨時丟出這個錯誤。
- `line_free_feature_names()`：回傳唯一允許的欄位名稱 tuple。內容是主客場、出賽計數、近 5 與近 10 場的箱型數據，加上傷病缺陣欄位。沒有參數。訓練前呼叫它，不要在訓練器裡再抄一份名單。
- `denied_line_feature_names()`：denied 是「明確拒絕」。回傳盤口線、兩邊價格、比賽讓分、總分、隱含得分這些欄位名稱。
- `is_denied_feature(name)`：is 是「是不是」。先把名稱轉成小寫，並把 `openingSpread` 這種駝峰拆成 `opening_spread`。`closing_`、`opening_`、`line_`、`prop_`、`implied_` 開頭的名稱會被拒絕。`Closingline` 和 `CLOSINGLINE` 沒有底線，只要小寫後以 `closing` 開頭也會被拒絕。名稱裡含 `odds` 或 `moneyline`，或以 `_odds` 結尾，也會被拒絕。`vig`、`line`、`spread`、`total`、`price`、`book`、`consensus` 只在整個名稱或用 `_` 切開的一段完全相等時才拒絕，所以 `vigorous` 不會被拒絕。`books` 這一段視為 `book`，所以 `n_books` 會被拒絕。
- `comparison_mae(actual, prediction, line, last10=None)`：comparison 是「放在一起比」。MAE 是平均絕對誤差。只使用盤口線有限的列。沒有線的列，即使預測很接近實際值，也不進預測、盤口、近 10 場這三個誤差。
- `assert_line_free_features(names)`：assert 是「斷言，不過就中止」。先檢查允許名單自己沒有被拒絕的名字，再檢查傳入的每一個名字都在允許名單上。`fit_edge_models` 在擬合前與丟掉全空欄之後各呼叫一次。

### `edge_picks.py`：預測已經算完之後才談邊

- `EdgePickError`：edge 是預測減盤口線，pick 是這一注的方向。缺欄位或參數衝突時丟出。
- `require_prediction_columns(frame)`：require 是「必須有」。檢查 `game_date`、`prediction`、`line`、`actual`、`over_price`、`under_price`。SPO-168 合併後呼叫 `evaluate_edge_picks` 時，資料框就要是這六欄。
- `market_is_eligible(...)`：market 是一個玩法（例如 player points）。eligible 是「夠格進入候選」。只有命中率區間下緣大於 0.524、ROI 區間下緣大於 0、日期至少 30、非平手注數至少 200，才回傳 True。剛好等於門檻是 False。
- `holm_adjust(p_values)`：Holm 是一種多重比較修正。把有限的 p 值調大，`None` 留在家族外面。回傳的順序與輸入相同。這個數會寫進候選檔，但不會改 `eligible`。
- `assign_picks(predictions, margin=0, force_side=None)`：assign 是「指派」。`side` 為 1 是大分，-1 是小分，0 是不下注。邊界剛好等於 margin 不下。`force_side` 設成 `"over"` 或 `"under"` 時忽略模型，用來算永遠買大、永遠買小。
- `date_cluster_bootstrap_mean(dates, values, draws, seed, null_threshold=None)`：同一天的列合成一個 cluster，再對天重抽。回傳點估計、2.5 與 97.5 百分位、以及「平均數小於等於門檻」的單側 p 值。不回傳每一抽的原始值。只有一天時，區間等於點估計。
- `summarize_picks(picks, draws, seed)`：summarize 是「彙總已經決定的注」。平手（實際值剛好等於盤口）不進命中率也不進 ROI。價格絕對值小於 100 的注仍算命中率與注數，但不進 ROI。沒有任何有價格的注時 ROI 是 null。
- `choose_margin(predictions, grid=(0.0, 0.5, 1.0))`：只吃呼叫者傳入的列。ROI 最高者勝，平手看命中率，再平手取較小的 margin。沒有任何格子有可計價的注時，margin 是 0。這個函式沒有測試集參數。研究流程傳入的 grid 是該玩法殘差標準差的倍數，不是固定的 0、0.5、1 分。
- `evaluate_edge_picks(predictions, train_mask=None, margin=None, ...)`：給另一個研究用的入口。`train_mask` 為 True 的列只用來選 margin。已經有 margin 就不要重選。兩個都不傳會丟錯。回傳裡的 `candidate` 含 `ticket_id`、`hit_rate`、`roi`、區間、`n_dates`、`n_picks`、`recorded_at`、`eligible`、`margin`。

### `edge_vs_line.py`：這一張票的兩種切分

- `EdgeStudyError`：研究流程的資料錯誤，例如抽樣次數小於 1，或訓練日沒有嚴格差在測試週之前。
- `EdgeFit`：一次擬合的結果。`models` 的鍵是玩法名稱。
- `calendar_weeks(start, end, block_days=7)`：從窗的第一天起每 7 天一塊，最後一塊收到窗的結束日。第一塊只當之後各週的歷史。
- `training_and_test_masks(dates, test_start, test_end)`：訓練是嚴格早於 `test_start` 的日期。測試是 `test_start` 到 `test_end`，兩端都含。若訓練日的最大值不早於測試日的最小值，就丟錯。
- `fit_edge_models(train, seed)`：只擬合總分型玩法。二元玩法（double-double、triple-double）不擬合。超參數與 `fit_baseline` 相同，`min_samples_leaf` 是 20，不做搜尋。
- `predict_market(fit, frame, market)`：沒有模型時回傳全是 NaN，之後就不會形成注。
- `split_training_dates(dates)`：split 是「切開」。把不重複的日期排序，前面約 80%（無條件捨去）拿去擬合，後面約 20% 拿來選 margin。只有一天時後面是空的。兩天以上時後面至少留一天。不要把測試日傳進來。
- `training_residual_sd(actual, predicted)`：residual 是實際值減預測，SD 是樣本標準差。這是早期擬合列上的尺度。少於兩筆或標準差是 0 時回傳 None。
- `scaled_margin_grid(residual_sd)`：scaled 是「按尺度放大」。格子是 0、0.5 倍、1 倍的殘差標準差。沒有標準差時格子只有 0。
- `margin_hit_grid_edge(margin, grid, scaled)`：hit grid edge 是「選到格子的兩端」。scaled 為真且選中的值貼著最小或最大格時回傳 True。
- `choose_scaled_margin(early_fit, early, held_out, market)`：用早期模型在 `early` 上算殘差標準差，再只在 `held_out` 上呼叫 `choose_margin`。`held_out` 是空的時不呼叫 `choose_margin`。margin 留在 0，`margin_chosen` 是 false，`hit_grid_edge` 也是 false，因為沒有任何格子被評過。殘差標準差缺失時仍會在只有 0 的格子上呼叫 `choose_margin`。測試日不能在這兩個框裡。選完之後，呼叫者要在完整訓練窗上重新擬合，再把這個 margin 套到測試週。
- `prediction_table(frame, market, predicted)`：把資料集的日期、盤口、實際值、兩邊價格排成 `evaluate_edge_picks` 要的六欄。若該列有 `prop_book_quotes_<market>`，價格改由貼出同一條盤口的莊家決定。沒有莊家貼出這條線時，這列的線被清掉，`unposted_line_skip` 是 1。
- `prices_at_posted_line(books, bet_line)`：prices 是價格，posted line 是「有莊家實際開出的那一條線」。只留下 `line` 等於 `bet_line` 的莊家。每一家的美式賠率先換成隱含機率，取中位數，再換回美式賠率。沒有任何莊家貼出這條線時，第三個回傳值是 False，呼叫者要跳過這注。這個函式不改 `median_prop_prices_at_t`。
- `book_quotes_at_t(...)`：quotes 是各莊家自己的線和價格，編成 JSON。`build_dataset` 在 `--include-prop-prices` 開啟時把它寫進 `prop_book_quotes_<market>`。它不是模型特徵。
- `injury_coverage(frame)`：數傷病覆蓋。欄位有存數字就算，包含 0。空白不算。只有 `injury_report_missing` 這個旗標不算。`Available` 對應的 `p_out` 0 算有值。計數的鍵是 `rows_with_recorded_injury_value`，因為 0 也算。`claim_injury_effect` 固定是 False。
- `run_edge_study(...)`：跑完 regime (a) 與 regime (b)。`eligible` 只看 walk-forward 合併後的池。`synthetic` 沒有預設值，呼叫時必須傳。為真時 `ran_against_database` 是 false、`real_database_metrics` 是 PENDING。明確傳 false 時這兩個欄改成這次輸入本身的結果。
- `render_report(result)`：把彙總寫成 Markdown。`synthetic` 為真時第一行標明這是假資料，文末寫真實資料庫的數字不在這次。不是合成資料時文末不寫那句。
- `main(argv=None)`：命令列。成功回傳 0，資料錯誤回傳 1。錯誤訊息若含 `://` 會在協定之前截斷，避免印出連線字串。

用法（在 `backend/`）：

```
DATABASE_URL="" python -m app.ml.edge_vs_line \
  --dataset tests/fixtures/spo164/dataset.json --synthetic \
  --out ../docs/decisions/SPO-164/synthetic_metrics.json \
  --report ../docs/decisions/SPO-164/synthetic_report.md \
  --eligibility-out ../docs/decisions/SPO-164/synthetic_eligibility.json
```

## Follow-ups

- Run the PENDING commands in `docs/decisions/SPO-164/results.md` on a local export. Do not commit the Parquet. Do not point it at `127.0.0.1:5434`.
- SPO-168 calls `line_free_feature_names` and `evaluate_edge_picks` after both branches merge. This branch does not add the 2020-21+ split.
- Injury rows still have no player ids. Coverage stays a count until that join exists. Do not read a coverage number as an injury effect.
- Blocks, double-double, and triple-double have no two-sided line, so they stay out of the pick score.

## Progress notes (for the docs PR)

SPO-164 measures whether a box-score and injury model, which never sees the prop line, beats that line as an over/under at the posted price. The line-free feature list and the edge pick evaluator are importable. The deny check is case-insensitive. MAE for the prediction, the line, and the last-10 mean uses only rows with a finite line. A synthetic run is labeled as such; a run that is not marked synthetic is not labeled pending. Injury coverage counts a stored zero. The count key is `rows_with_recorded_injury_value`. The missing-report flag alone does not. A real-database command passes `--from-database`. `--synthetic` is only for the fixture. Last-10 error uses the raw last-10 column and does not fall back to last-5. `synthetic` has no default. The base column list and line SQL are a checked-in fixture from commit 19b7725, not a git fetch. The walk-forward margin is chosen per market on the later training dates, as a multiple of that market's training residual SD, then applied after a refit. The test week is scored only at that frozen margin. An empty held-out slice does not choose a margin, and `hit_grid_edge` stays false. The posted-line price keeps the book's vig: the median is taken over implied probabilities, so two sides at -110 stay -110. `code_version` is the short SHA `resolve_code_version` reads from HEAD when the fixture is written. The checked-in fixture records `95516d0`, the tree that produced those numbers. The command ran before that commit existed, so the SHA was stamped afterward. A later commit does not restamp it. `--code-version` overrides the git SHA. `median_prop_prices_at_t` is unchanged. It is called only from `prop_price_feature_values`, which is called only from `build_dataset`. Services, routes, and daily picks do not call it. Checked-in output is a synthetic fixture: every market is ineligible. Real-database metrics are not copied into this summary. The 2020-21+ dataset stays on SPO-168.
