# SPO-162 — Results

## Synthetic fixture

The fixture is `backend/tests/fixtures/spo162/`. It is 13 made-up rows. Six training rows are below the leaf size of 20, so the trees do not split. A sum model predicts the training mean. Points labels in train are 10, 10, 30, 30, 10, 30, so the mean is 20. The four scored validation labels are 10, 30, 10, 30, so points MAE is 10 and pinball at 0.5 is 5. The last-10 points value is 10, so the naive points MAE is also 10. The other sum markets are constant, so both MAE values are 0. Double-double training rate is 0.5, so Brier is 0.25. Triple-double training rate is 1/6, so Brier is (1/6) squared.

Command, from `backend/`, with `DATABASE_URL` empty:

```
DATABASE_URL="" python -m app.ml.retrain_two_seasons \
  --dataset tests/fixtures/spo162/strict.json \
  --dataset-placeholder tests/fixtures/spo162/placeholder.json \
  --cutoff 2026-01-15 \
  --bootstrap-draws 5000 \
  --seed 162 \
  --out ../docs/decisions/SPO-162/synthetic_metrics.json \
  --report ../docs/decisions/SPO-162/synthetic_report.md
```

The run used scikit-learn 1.9.1. It did not query a database. Recommendation: `keep_box_score`. Train rows 6. Validation rows 5. Shared scored rows 4. Train dates end 2026-01-15. Validation dates start 2026-01-16. Validation game dates: 2, which is below the gate of 8.

Every sum-market interval against the naive mean and against the box-score arm is 0. A tie is not a win. Triple-double Brier differs from the naive rate by about 1e-17. That is floating-point dust. The rule treats a gap smaller than 1e-9 as a tie.

Strict scored rows: injury share 0.5, game-odds share 0, prop-line share 1 (points only). Placeholder scored rows: game-odds share 1. The placeholder flag did not change the prop column. 2025-26 regular-season pregame prop-line share is 1.0, so `worth_a_ticket` is false on this fixture. Real data can still fall under 0.20.

Full lines are in `synthetic_report.md`. `code_version` in the JSON is the short SHA of the commit that added this trainer. Re-run the command on that commit if the field still says a placeholder.

## PENDING — real database

No real-database number is in this file. Do not point the export at `127.0.0.1:5434`. Put the connection string in `ML_DATABASE_URL` and do not print it. Do not commit the Parquet files.

From `backend/`:

```
python -m app.ml.build_dataset \
  --dsn-env ML_DATABASE_URL \
  --seasons 2023:2025 \
  --hours-before-tip 3 \
  --include-prop-lines \
  --out <local-strict.parquet>

python -m app.ml.build_dataset \
  --dsn-env ML_DATABASE_URL \
  --seasons 2023:2025 \
  --hours-before-tip 3 \
  --include-prop-lines \
  --admit-placeholder-openers \
  --placeholder-era-before 2026-01-01 \
  --out <local-placeholder.parquet>

DATABASE_URL="" python -m app.ml.retrain_two_seasons \
  --dataset <local-strict.parquet> \
  --dataset-placeholder <local-placeholder.parquet> \
  --cutoff 2026-01-15 \
  --out <local-metrics.json> \
  --report <local-report.md>
```

`--dataset-injury` is optional. The default `--absence-source reported` already writes the official injury columns onto the strict export. Use the overlay only when those columns come from a separate file. The recommendation rule in `protocol.md` is already fixed. Fill this section with the JSON `recommendation_code`, the coverage shares, and the intervals. Do not paste player rows.
