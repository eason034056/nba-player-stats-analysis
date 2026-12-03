# SPO-168 results

## Synthetic

This PR checks the split, the feature guard, and the MAE on hand-built rows. It does not fit a real export. The checks live in `backend/tests/test_spo168_multiseason_line_free.py`.

On that fixture the points model predicts 10, the training mean. Validation MAE is 4. The last-10 MAE on the same two rows is 1. The test fold has one row with a last-10 mean. Its model MAE is 10 and its last-10 MAE is 2. The other test row has no last-10 and no last-5, so both means leave it out. Those numbers are the arithmetic means of the absolute errors, not a fit on real games.

Injury share on that fixture is 0. The rows have no injury values. That is the empty case, not a measurement of the database.

## PENDING real data

Do not fill this section until the real export is scored.

Build the export with the existing exporter, seasons `2020:2025`, prop lines left off, absence source `reported`. The export reads a private read-only copy of the history database. Do not put a real password in the command, and do not use port 5434. From the repo root:

```
ML_DATABASE_URL=postgresql://<user>@<host>:<port>/<db> python -m app.ml.build_dataset \
    --dsn-env ML_DATABASE_URL \
    --seasons 2020:2025 \
    --hours-before-tip 3 \
    --absence-source reported \
    --out player_games.parquet
```

Then, from `backend/`, score that file. This second command does not open a database:

```
python -m app.ml.retrain_multiseason \
    --dataset player_games.parquet \
    --predictions predictions.json \
    --provenance provenance.json
```

Record, from the provenance file:

- Injury share per season. Treat 2020-21 through 2023-24 as unusable for injury features until the backfill and the player-id match are in the export. The real run waits for that.
- MAE against the last-10 mean on 2024-25. If every comparable sum market is worse than the last-10 mean, stop. Do not score 2025-26. A tie does not stop the run. The margin chosen on 2024-25 is chosen on placeholder lines.
- After hyperparameters and the margin are chosen on 2024-25 only, score 2025-26 once.
- Primary pick lines are regular-season games from 2026-01-27 through 2026-03-22. Other 2025-26 regular-season dates are placeholder lines and stay labelled that way.
- Hit rate, ROI, and date-cluster intervals come from the SPO-164 evaluator. They are not in this command's output. `pick_scores.status` stays `pending` until that evaluator is passed in.
