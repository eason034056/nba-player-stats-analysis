# SPO-164 results

The protocol in `protocol.md` was written before this file. The thresholds were not changed after these numbers.

## Synthetic fixture

`synthetic_metrics.json`, `synthetic_report.md`, and `synthetic_eligibility.json` are a made-up fixture. `data_label` is `synthetic fixture, not real players`. `real_database_metrics` is `PENDING`. `ran_against_database` is false. `code_version` is `95516d0`. That field is the short git SHA from `resolve_code_version` when the fixture command runs. The command reads `HEAD`, and `--code-version` overrides it. These numbers were produced by the tree recorded as `95516d0`. The command ran before that commit existed, so the file was stamped to that SHA afterward. A later commit does not change the SHA unless the fixture is written again. Bootstrap draws are 2000 and the seed is 164.

The fixture puts the points, rebounds, assists, and combo actuals at 20 or 30, with the last-10 column equal to that actual. The line is the repeating noise 1 through 5. Opening spread, total, and implied points are set equal to the points actual on purpose. Those columns are not in the fitted list. The fitted names are the 21 box-score columns. Every injury column was empty on the training rows and was dropped. Injury coverage is 0 of 60 training rows. `claim_injury_effect` is false.

On that fixture the walk-forward points hit rate is 1.0000 and the ROI is 0.9091, which is `100/110`, the profit of a -110 winner. The correlation of the prediction with the line is 0.0000. The line MAE is 22 and the prediction MAE is about 0, because the tree can read `pts_last_10`. Always-over also wins every points bet, because the toy line sits far below the stat. That is not an edge.

Threes and steals use actual 0 or 1 and a constant line of 3.5. The model and always-under win. Always-over loses. The correlation is null because the line does not vary.

Blocks, double-double, and triple-double have no line. Blocks has 0 picks. The two binary markets are stubs and stay ineligible.

Walk-forward scores two weeks: `2026-02-03` through `2026-02-09` (train max `2026-01-27`) and `2026-03-17` through `2026-03-22` (train max `2026-02-03`). Each test date is after its train max. The margin is chosen on the later training dates only, as 0, 0.5, or 1 times that market's training residual SD. On this fixture the chosen margin is 0, and that 0 is the low end of the grid for every lined market (`hit_grid_edge` true). Blocks have no residual SD, so the edge flag is false. Each lined row is one book at its own line, so those markets skip 0 rows and keep 20 picks. Blocks have no line and no quote, so the walk-forward counts 20 unposted-line skips and still 0 picks. Picks are 20 and dates are 2, both below the gates of 200 and 30, so every market is ineligible. The hit-rate interval is `[1, 1]` and Holm p-values are about 0.0045. Holm is reported and does not flip `eligible`.

The SPO-162 real-opener subset (reported only) has 30 picks on 3 dates for the lined sum markets, the same hit rate and ROI, and the same correlation. It does not set `eligible`.

## Real database

This run used a private read-only copy of the history database. The Parquet file is not in the repository. Seasons in the export are 2023 through 2025. The study itself uses regular-season 2024 and 2025 pregame rows only. This study does not add a season before 2024. Cutoff 2026-01-15. Real-opener window 2026-01-27 through 2026-03-22. Bootstrap 2000 draws, seed 164, clustered by game date. `code_version` is `95516d0`. `ran_against_database` is true.

The dataset was re-exported at this commit so each market has a `prop_book_quotes_<market>` column when prices are on. Those columns are denied as model inputs. The model is fit on box-score and injury features only. The line is used only to form edge = prediction − line at selection and scoring.

A market is eligible only when, on the weekly walk-forward pool, the date-clustered hit-rate 95% CI low is above 52.4%, the ROI CI low is above 0, picks are at least 200, and dates are at least 30. Walk-forward ran by default: 7 test weeks, 2026-02-03 through 2026-03-22, 42 game dates. The week of 2026-01-27 through 2026-02-02 is training history only. The margin is 0, 0.5, or 1 times that market's training residual SD, chosen only on real-opener-window training dates (7 to 43 dates per fold), never on a test date. A pick is priced only from books that posted the exact bet line, using the median implied probability with the book's vig kept in. A line no book posted is not a pick.

Rows whose median line no book posted are excluded, so pick counts and ROI describe a selected subset. This drops 32% of points_rebounds rows, 30% of points_assists, 21% of rebounds_assists and 7.8% of points. The median of two books that disagree is often a whole number no book offered. `lined rows excluded (median line not posted)` counts those rows. `would-be picks excluded` counts the picks those dropped rows would have been. MAE for the model, the line, and the last-10 mean is computed on the same lined rows that remain.

**No market is eligible.**

| market | picks | dates | hit rate [95% CI] | ROI [95% CI] | lined rows excluded (median line not posted) | would-be picks excluded | MAE model / line / last-10 | eligible |
|---|---:|---:|---|---|---:|---:|---|---|
| points | 250 | 37 | 52.0% [46.2%, 59.5%] | -3.6% [-14.3%, 10.3%] | 387 | 24 | 5.05 / 4.81 / 5.08 | no |
| rebounds | 944 | 35 | 49.9% [46.8%, 52.8%] | -8.4% [-14.6%, -2.6%] | 244 | 40 | 2.06 / 1.98 / 2.08 | no |
| assists | 2849 | 41 | 52.5% [50.6%, 54.5%] | -5.6% [-9.2%, -1.9%] | 211 | 111 | 1.64 / 1.59 / 1.65 | no |
| points_rebounds | 58 | 28 | 62.1% [50.0%, 75.0%] | 16.2% [-7.4%, 40.3%] | 1451 | 28 | 5.94 / 5.59 / 5.98 | no |
| points_assists | 622 | 39 | 48.9% [44.7%, 52.4%] | -8.8% [-16.7%, -2.3%] | 1114 | 314 | 5.74 / 5.41 / 5.80 | no |
| rebounds_assists | 825 | 37 | 52.8% [50.3%, 55.7%] | -2.2% [-7.2%, 3.1%] | 781 | 113 | 2.92 / 2.81 / 2.97 | no |
| points_rebounds_assists | 147 | 35 | 49.7% [43.2%, 59.1%] | -8.4% [-20.4%, 9.0%] | 832 | 31 | 6.49 / 6.08 / 6.54 | no |
| threes | 252 | 32 | 60.7% [56.1%, 66.9%] | -2.2% [-10.0%, 7.5%] | 83 | 1 | 1.1336 / 1.14 / 1.1306 | no |
| steals | 745 | 33 | 55.3% [51.8%, 58.6%] | -15.7% [-21.2%, -10.5%] | 84 | 6 | 0.80 / 0.83 / 0.82 | no |
| blocks | 0 | 0 | n/a | n/a | 0 | 0 | n/a | no |

Per-fold chosen margins (0 / 0.5 / 1 × training residual SD; E = grid edge):

| fold | test week | train max | points | rebounds | assists | points_rebounds | points_assists | rebounds_assists | points_rebounds_assists | threes | steals | blocks |
|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 2026-02-03..2026-02-09 | 2026-02-02 | 2.829 (0.50σ) | 2.351 (1.00σ)E | 0.000 (0.00σ)E | 6.788 (1.00σ)E | 6.215 (1.00σ)E | 0.000 (0.00σ)E | 7.378 (1.00σ)E | 1.168 (1.00σ)E | 0.869 (1.00σ)E | 0.000 (0.00σ)E |
| 2 | 2026-02-10..2026-02-16 | 2026-02-09 | 2.834 (0.50σ) | 0.000 (0.00σ)E | 0.000 (0.00σ)E | 6.796 (1.00σ)E | 3.110 (0.50σ) | 0.000 (0.00σ)E | 3.689 (0.50σ) | 0.584 (0.50σ) | 0.435 (0.50σ) | 0.000 (0.00σ)E |
| 3 | 2026-02-17..2026-02-23 | 2026-02-12 | 5.662 (1.00σ)E | 0.000 (0.00σ)E | 0.000 (0.00σ)E | 6.786 (1.00σ)E | 3.106 (0.50σ) | 3.211 (1.00σ)E | 7.369 (1.00σ)E | 1.169 (1.00σ)E | 0.872 (1.00σ)E | 0.000 (0.00σ)E |
| 4 | 2026-02-24..2026-03-02 | 2026-02-23 | 5.677 (1.00σ)E | 2.363 (1.00σ)E | 0.000 (0.00σ)E | 6.803 (1.00σ)E | 3.116 (0.50σ) | 1.608 (0.50σ) | 7.390 (1.00σ)E | 0.585 (0.50σ) | 0.437 (0.50σ) | 0.000 (0.00σ)E |
| 5 | 2026-03-03..2026-03-09 | 2026-03-02 | 5.690 (1.00σ)E | 2.364 (1.00σ)E | 0.000 (0.00σ)E | 6.812 (1.00σ)E | 3.120 (0.50σ) | 3.217 (1.00σ)E | 7.401 (1.00σ)E | 1.174 (1.00σ)E | 0.438 (0.50σ) | 0.000 (0.00σ)E |
| 6 | 2026-03-10..2026-03-16 | 2026-03-09 | 5.690 (1.00σ)E | 2.367 (1.00σ)E | 1.695 (1.00σ)E | 6.822 (1.00σ)E | 6.239 (1.00σ)E | 3.222 (1.00σ)E | 7.398 (1.00σ)E | 1.174 (1.00σ)E | 0.875 (1.00σ)E | 0.000 (0.00σ)E |
| 7 | 2026-03-17..2026-03-22 | 2026-03-16 | 5.685 (1.00σ)E | 2.367 (1.00σ)E | 1.702 (1.00σ)E | 6.827 (1.00σ)E | 0.000 (0.00σ)E | 3.227 (1.00σ)E | 7.391 (1.00σ)E | 1.178 (1.00σ)E | 0.438 (0.50σ) | 0.000 (0.00σ)E |

49 of 63 market-folds chose a margin at the edge of the 0 / 0.5 / 1 sigma grid, and the held-out samples are small (median 80 picks). The 63 leaves out blocks. Blocks are marked E on all 7 folds. The result is that an edge was not demonstrated. It was not disproved. Changing the grid is out of scope for this PR.

39,419 of 39,524 training rows have a non-null injury value, but 0 of 39,524 rows have a non-zero who-is-out value. `injury_report_missing` is non-zero on 105 of 39,524 training rows. `unmatched_listed_n` also varies. No injury effect is claimed. Injury rows still do not have player ids.

Threes are expensive favorites, not cheap overs. The walk-forward pool is 252 picks, hit rate 60.7% [56.1%, 66.9%], ROI -2.2% [-10.0%, 7.5%]. The median taken-side price is -165, and the break-even hit rate at that price is 62.3%. Overs hit 57.5% (ROI -7.4%). Unders hit 66.3% on 92 picks (ROI +6.9% [-6.2%, +19.0%], not significant). The hit-rate interval clears 52.4%, and the ROI interval does not, so threes stay ineligible. The model MAE is 1.1336 and the last-10 mean is 1.1306, so the model is slightly worse.

These numbers were reproduced independently: 0 cells differed on re-export, and all 10 markets and 63 fold margins match. No eligibility decision flips across 10 other seeds.

Points picks go from 2,999 in the earlier run to 250 here. Assists folds 1 through 5 picked margin 0. The largest unposted-line skips are on the combo markets.

From `backend/`:

```
python -m app.ml.build_dataset \
  --dsn-env ML_DATABASE_URL \
  --seasons 2023:2025 \
  --hours-before-tip 3 \
  --include-prop-lines \
  --include-prop-prices \
  --out <local-spo164.parquet>
```

The next command reads that file and does not open a database. `DATABASE_URL=""` is only for that reason.

```
DATABASE_URL="" python -m app.ml.edge_vs_line \
  --dataset <local-spo164.parquet> \
  --from-database \
  --cutoff 2026-01-15 \
  --real-opener-window 2026-01-27:2026-03-22 \
  --bootstrap-draws 2000 \
  --seed 164 \
  --out <local-spo164-metrics.json> \
  --report <local-spo164-report.md> \
  --eligibility-out <local-spo164-eligibility.json>
```

That run passes `--from-database`. `--synthetic` is only for the fixture run. The candidate file is not `data/model_eligibility.json`. Do not commit the Parquet file. Do not print the database setting.
