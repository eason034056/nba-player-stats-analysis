# SPO-162 — Results

## Synthetic fixture

The fixture is `backend/tests/fixtures/spo162/`. It is 13 made-up rows. Six training rows are below the leaf size of 20, so the trees do not split. A sum model predicts the training mean. Points labels in train are 10, 10, 30, 30, 10, 30, so the mean is 20. The four scored validation labels are 10, 30, 10, 30, so points MAE is 10 and pinball at 0.5 is 5. The last-10 points value is 10, so the naive points MAE is also 10. The other sum markets are constant, so both MAE values are 0. Double-double training rate is 0.5, so Brier is 0.25. Triple-double training rate is 1/6, so Brier is (1/6) squared.

Command, from `backend/`, with `DATABASE_URL` empty:

```
DATABASE_URL="" python -m app.ml.retrain_two_seasons \
  --dataset tests/fixtures/spo162/strict.json \
  --dataset-placeholder tests/fixtures/spo162/placeholder.json \
  --dataset-exclude-props-at-t tests/fixtures/spo162/exclude.json \
  --cutoff 2026-01-15 \
  --real-opener-window 2026-01-27:2026-03-22 \
  --bootstrap-draws 5000 \
  --seed 162 \
  --out ../docs/decisions/SPO-162/synthetic_metrics.json \
  --report ../docs/decisions/SPO-162/synthetic_report.md
```

The run used scikit-learn 1.9.1. It did not query a database. Recommendation: `keep_box_score`. The printed sentence says the exactly-T exclusion is not the baseline and that prop arms are not measurable. Train rows 6. Validation rows 5. Shared scored rows 4. Train dates end 2026-01-15. Validation dates start 2026-01-16. Validation game dates: 2, which is below the gate of 8. The default real-opener window keeps 2 of those scored rows, on 1 game date (2026-02-01). Points MAE on that subset is still 10. `synthetic_metrics.json` holds summary stats (counts, MAE, pinball, Brier, calibration bins, and interval endpoints). It does not store bootstrap draws or per-row arrays.

Every sum-market interval against the naive mean and against the box-score arm is 0. A tie is not a win. Triple-double Brier differs from the naive rate by about 1e-17. That is floating-point dust. The rule treats a gap smaller than 1e-9 as a tie.

Strict scored rows: injury share 0.5, game-odds share 0, prop-line share 1 (points only, standing in for `snapshot_at <= T`). The exclude-exact-T file clears those prop columns, so that share is 0 on both seasons. `exact_t_is_load_bearing` is true on this toy file and `tip_admission_worth_a_ticket` is false. Placeholder scored rows: game-odds share 1. The placeholder flag did not change the prop column. Arm (b) is fit as specified and is not tuned. The official injury rows on the real database currently have no player ids.

Full lines are in `synthetic_report.md`. The JSON `code_version` is the short SHA of the commit that set the prop clock, `3f838b4`.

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
  --exclude-props-at-T \
  --out <local-exclude.parquet>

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
  --dataset-exclude-props-at-t <local-exclude.parquet> \
  --cutoff 2026-01-15 \
  --real-opener-window 2026-01-27:2026-03-22 \
  --out <local-metrics.json> \
  --report <local-report.md>
```

All three exports use `--include-prop-lines`. The placeholder file adds only `--admit-placeholder-openers`. The exclude file adds only `--exclude-props-at-T`. `--dataset-injury` is optional. The default `--absence-source reported` already writes the official injury columns. Those real rows currently have no player ids. Do not tune arm (b) around that. Use the overlay only when the injury columns come from a separate file. The recommendation rule in `protocol.md` is already fixed. Fill this section with the JSON `recommendation_code`, both prop-line shares, and the intervals. Do not paste player rows.
