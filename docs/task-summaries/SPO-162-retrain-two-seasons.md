# SPO-162 — Retrain the baseline on two seasons

- **Ticket:** SPO-162
- **Branch:** `feature/SPO-162-retrain-two-seasons`
- **Base:** `dev`

## Design (written before the code)

**Types**

- `Arm`: `name`, `feature_columns`, `source_rule`, `dataset` (`strict` or `placeholder`), and three booleans (`uses_injury`, `uses_odds`, `uses_prop_line`).
- `TimeSplit`: `cutoff`, `train`, `validation`, `excluded_not_pregame`, `excluded_not_regular`, `ignored_other`.

**Split**

One cutoff, default `2026-01-15`. Train is 2024-25 regular-season pregame rows plus 2025-26 regular-season pregame rows on or before the cutoff. Validation is 2025-26 regular-season pregame rows strictly after the cutoff. Season 2026-27 raises. The reason for one cutoff, not a walk-forward, is in `docs/decisions/SPO-162/protocol.md`.

**Arms**

`box_score`, `injury`, `odds`, `both`, `both_placeholder`. One shared mask: every catalog label is present and the last-10 naive exists for every sum market. The fit calls `fit_baseline` when the extra columns are all missing on the training rows, and `fit_arm` otherwise. Same hyperparameters. No second model class.

Prop columns are one shared list because both trainers take one feature list for every market. `prop_line_<market>` is built only from that market's snapshots. A non-null line is visible to every market's model. A per-market fit loop would be a second trainer.

**Prop filter**

`snapshot_at < T`. Exactly T is out. A tip stamp is out. The placeholder flag is not an argument. `--include-prop-lines` defaults off and does not change `OUTPUT_COLUMNS`.

## Data flow

Written in `docs/decisions/SPO-162/protocol.md` before the fixture numbers. T comes from `prediction_instant`. The export is `assemble_dataset`. The fit is `fit_baseline` / `fit_arm`. The interval is `date_cluster_bootstrap_delta`. This command does not open a database.

## Blast radius

The only existing module edited is `backend/app/ml/build_dataset.py`. New arguments default off.

| Caller | What it does with the change |
|---|---|
| `assemble_dataset` | Tests in SPO-138j/k/l, SPO-147, SPO-153, SPO-154, SPO-155, SPO-161, and `export_dataset`. `include_prop_lines` defaults false, so a non-empty `prop_snapshots` list is ignored and the row keys stay `OUTPUT_COLUMNS`. |
| `export_dataset` / `build_dataset` CLI | Queries `player_prop_snapshots` only when `--include-prop-lines` is set. SQL does not apply T. |
| `frame_from_rows` | Adds prop columns only when the first row already has `prop_line_player_points`. |
| `output_columns` | New. Default return is `OUTPUT_COLUMNS`. |
| `FEATURE_SOURCES`, `READ_QUERIES`, `require_feature_source("player_prop_snapshots")` | Not edited. The table stays rejected on the default allow-list. |
| `train_baseline.py`, `ablation_injury.py` | Not edited. Open PR #144 owns those diffs. |
| `baseline.py`, `asof.py`, `sources.py`, `load.py`, `game_odds.py`, `placeholder_openers.py`, `absence.py` | Not edited. |
| `docs/progress.md` | Not edited. |

## Summary

`python -m app.ml.retrain_two_seasons` trains on 2024-25 plus the start of 2025-26 and scores five feature arms on the rest of 2025-26. It reuses `fit_baseline`, `fit_arm`, the last-10 naive, and the date-cluster bootstrap. Prop lines are an opt-in column and use a stricter clock than grading. This change does not flip a production flag and does not query a database.

## Changes

| Area | Files | Change |
|---|---|---|
| Prop column | `backend/app/ml/prop_lines.py` | New. Strict `snapshot_at < T` median line. Loader refuses the flag-off path. |
| Export hook | `backend/app/ml/build_dataset.py` | `--include-prop-lines`, default off. Appends columns only when the flag is on. |
| Retrain | `backend/app/ml/retrain_two_seasons.py` | New CLI. Cutoff split, five arms, shared mask, coverage, bootstrap, recommendation rule. |
| Fixtures | `backend/tests/fixtures/spo162/`, `backend/tests/spo162_rows.py` | 13 synthetic rows. Hand MAE is 10 on points. |
| Tests | `backend/tests/test_spo162_retrain_two_seasons.py` | Leak split, 2026 raise, shared mask, strict prop filter, default columns, hand metrics, recommendation cases. |
| Docs | `docs/decisions/SPO-162/protocol.md`, `leakage_risk.md`, `results.md` | Protocol, leakage, synthetic result, PENDING real-database commands. |

## Why

The SPO-158 baseline trains on 2024-25 only and loses to the last-10 mean on every sum market. A two-season fit with injury columns and odds columns is the next measurement. The recommendation rule is written before the real numbers so the later run cannot pick a rule after seeing the score.

## Tests

Backend suite from `backend/`, `DATABASE_URL` set to a throwaway Postgres 16 on `127.0.0.1:5441` (not `5434`), `psql` 16.15 on `PATH`, Redis on `127.0.0.1:6379`: **2201 passed, 17 skipped, 4 xfailed**. `requirements.txt` and `requirements-test.txt` were installed.

`TestVpcIdConsole` (3 tests) skipped because `terraform` is not on `PATH`. That is the same skip SPO-161 recorded. They are part of the 17 skips.

New tests: 11 passed. Related dataset tests (SPO-138j/k/l, SPO-147, SPO-153, SPO-154, SPO-155, SPO-161, no database): 113 passed.

Ruff `0.17.4` with `--select E9,F63,F7,F82` passed on the edited modules. `compileall` passed.

### CLI fixture summary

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

Keep the box-score arm. Validation has 2 game dates and the rule needs at least 8. No arm beat the naive last-10 mean and the box-score arm on every sum market. A tie is not a win. The placeholder arm is not the baseline. The flag stays off.

Train rows 6. Validation rows 5. Shared scored rows 4. Max train date 2026-01-15. Min validation date 2026-01-16. Points MAE 10 and pinball 5 for every arm and for the naive mean. Rebounds MAE 0. Double-double Brier 0.25. Triple-double Brier is (1/6) squared; the printed gap versus the naive rate is about 1e-17 and the rule treats anything under 1e-9 as a tie. Strict scored injury share 0.5, game-odds share 0, prop-line share 1. Placeholder game-odds share 1. `worth_a_ticket` is false on this fixture because the prop share is 1.0. Real data can still be under 0.20.

`synthetic_metrics.json` records `code_version` as the short SHA of the commit that added the trainer. The file has aggregates only. It has no player id and no database URL.

## Mutation check

Each break was restored. The suite of 11 tests passed again after the restore.

| Guard | Break | Result |
|---|---|---|
| No leak | Validation predicate changed from `dates > cutoff` to `dates >= cutoff` | `test_split_never_leaks_and_2026_raises` failed. `RetrainError`: max train 2026-01-15 and min validation 2026-01-15. |
| Shared mask | `shared_ready_mask` returned all True | Split test asserted 5 scored rows instead of 4. Hand-metric run raised `RetrainError`: arms are scored on different row sets. |
| Strict prop filter | `snapshot_at < T` changed to `<=` | Exactly T returned true. The median became 55.5 instead of 11 because the line stamped at T was kept. |

## Workflow

| Step | Status |
|---|---|
| Read the named modules and the SPO-155/158/161 docs, write the data flow | Ran. Data flow is in `protocol.md`. |
| Sketch types, then implement | Ran. `Arm` and `TimeSplit` are in `retrain_two_seasons.py`. |
| Full backend suite and the fixture CLI | Ran. Counts and the CLI sentence are above. |
| Blast radius | Ran. Table above. |
| Mutation check | Ran. Table above. |
| CI after push | Reported from the five GitHub checks after the push. |

## Follow-ups

- Run the PENDING commands in `docs/decisions/SPO-162/results.md` on a restored copy. Do not point them at `127.0.0.1:5434`. Do not commit the Parquet.
- If the 2025-26 strict prop-line share is below 0.20, a separate ticket can ask whether a prop version of the placeholder flag is worth building. This change does not add it.
- Do not flip the production baseline or the placeholder flag from this JSON. `both_placeholder` is never the selected arm.
