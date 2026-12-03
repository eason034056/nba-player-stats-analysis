# SPO-164 results

The protocol in `protocol.md` was written before this file. The thresholds were not changed after these numbers.

## Synthetic fixture

`synthetic_metrics.json`, `synthetic_report.md`, and `synthetic_eligibility.json` are a made-up fixture. `data_label` is `synthetic fixture, not real players`. `real_database_metrics` is `PENDING`. `ran_against_database` is false. `code_version` is `95516d0`. That field is the short git SHA from `resolve_code_version` when the fixture command runs. The command reads `HEAD`, and `--code-version` overrides it. These numbers were produced by the tree recorded as `95516d0`. The command ran before that commit existed, so the file was stamped to that SHA afterward. A later commit does not change the SHA unless the fixture is written again. Bootstrap draws are 2000 and the seed is 164.

The fixture puts the points, rebounds, assists, and combo actuals at 20 or 30, with the last-10 column equal to that actual. The line is the repeating noise 1 through 5. Opening spread, total, and implied points are set equal to the points actual on purpose. Those columns are not in the fitted list. The fitted names are the 21 box-score columns. Every injury column was empty on the training rows and was dropped. Injury coverage is 0 of 60 training rows. `claim_injury_effect` is false.

On that fixture the walk-forward points hit rate is 1.0000 and the ROI is 0.9091, which is `100/110`, the profit of a -110 winner. The correlation of the prediction with the line is 0.0000. The line MAE is 22 and the prediction MAE is about 0, because the tree can read `pts_last_10`. Always-over also wins every points bet, because the toy line sits far below the stat. That is not an edge.

Threes and steals use actual 0 or 1 and a constant line of 3.5. The model and always-under win. Always-over loses. The correlation is null because the line does not vary.

Blocks, double-double, and triple-double have no line. Blocks has 0 picks. The two binary markets are stubs and stay ineligible.

Walk-forward scores two weeks: `2026-02-03` through `2026-02-09` (train max `2026-01-27`) and `2026-03-17` through `2026-03-22` (train max `2026-02-03`). Each test date is after its train max. The margin is chosen on the later training dates only, as 0, 0.5, or 1 times that market's training residual SD. On this fixture the chosen margin is 0, and that 0 is the low end of the grid for every lined market (`hit_grid_edge` true). Blocks have no residual SD, so the edge flag is false. No pick is skipped for an unposted line, because each fixture row is one book at its own line. Picks are 20 and dates are 2, both below the gates of 200 and 30, so every market is ineligible. The hit-rate interval is `[1, 1]` and Holm p-values are about 0.0045. Holm is reported and does not flip `eligible`.

The SPO-162 real-opener subset (reported only) has 30 picks on 3 dates for the lined sum markets, the same hit rate and ROI, and the same correlation. It does not set `eligible`.

## PENDING — real database

No real-database number is in this file. Do not point the export at `127.0.0.1:5434`. Put the connection string in `ML_DATABASE_URL` and do not print it. Do not commit the Parquet file. Do not add seasons before 2024 to this study. That dataset belongs to SPO-168.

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

That run passes `--from-database`. `--synthetic` is only for the fixture run. The candidate file is not `data/model_eligibility.json`.
