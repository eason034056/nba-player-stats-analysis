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

`asof.py` builds T and does not compare it. Game odds use `row_is_visible`: `snapshot_at <= T`. Prop lines call `line_visible_at_t`, the same comparison. Exactly T is in. A snapshot after T is out. `--exclude-props-at-T` defaults off and drops only the equal instant. Arm `both_exclude_exact_t` is (d'), the both columns from that export. It is never the selected baseline. Official injury rows on the real database currently have no player ids. Arm (b) is built and not tuned.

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

`python -m app.ml.retrain_two_seasons` trains on 2024-25 plus the start of 2025-26 and scores six feature arms on the rest of 2025-26. It reuses `fit_baseline`, `fit_arm`, the last-10 naive, and the date-cluster bootstrap. Prop lines are an opt-in column and use the same `snapshot_at <= T` clock as game odds. A second flag drops exact T. This change does not flip a production flag and does not query a database.

## Changes

| Area | Files | Change |
|---|---|---|
| Prop column | `backend/app/ml/prop_lines.py` | New. `snapshot_at <= T`, same as game odds. `--exclude-props-at-T` drops exact T. |
| Export hook | `backend/app/ml/build_dataset.py` | `--include-prop-lines` and `--exclude-props-at-T`, both default off. |
| Retrain | `backend/app/ml/retrain_two_seasons.py` | New CLI. Cutoff split, six arms, shared mask, coverage with and without exact T, bootstrap, recommendation rule. |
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
  --dataset-exclude-props-at-t tests/fixtures/spo162/exclude.json \
  --cutoff 2026-01-15 \
  --bootstrap-draws 5000 \
  --seed 162 \
  --out ../docs/decisions/SPO-162/synthetic_metrics.json \
  --report ../docs/decisions/SPO-162/synthetic_report.md
```

Keep the box-score arm. Validation has 2 game dates and the rule needs at least 8. No arm beat the naive last-10 mean and the box-score arm on every sum market. A tie is not a win. The placeholder arm is not the baseline. The flag stays off.

Train rows 6. Validation rows 5. Shared scored rows 4. Max train date 2026-01-15. Min validation date 2026-01-16. Points MAE 10 and pinball 5 for every arm and for the naive mean. Rebounds MAE 0. Double-double Brier 0.25. Triple-double Brier is (1/6) squared; the printed gap versus the naive rate is about 1e-17 and the rule treats anything under 1e-9 as a tie. Strict scored injury share 0.5, game-odds share 0, prop-line share 1. Exclude-exact-T prop-line share is 0 on 2024-25 and on 2025-26. `exact_t_is_load_bearing` is true on this toy file. `tip_admission_worth_a_ticket` is false. Placeholder game-odds share 1.

`synthetic_metrics.json` records `code_version` `3f838b4`. The file has aggregates only. It has no player id and no database URL. The printed sentence also says the exactly-T exclusion is not the baseline and that flag stays off.

## Mutation check

Each break was restored. The suite of 11 tests passed again after the restore.

| Guard | Break | Result |
|---|---|---|
| No leak | Validation predicate changed from `dates > cutoff` to `dates >= cutoff` | `test_split_never_leaks_and_2026_raises` failed. `RetrainError`: max train 2026-01-15 and min validation 2026-01-15. |
| Shared mask | `shared_ready_mask` returned all True | Split test asserted 5 scored rows instead of 4. Hand-metric run raised `RetrainError`: arms are scored on different row sets. |
| Exact T kept by default | The equal instant was dropped even when `--exclude-props-at-T` was off | `snapshot_visible_at_t(T, T)` was false. The default median became 11 instead of 55.5. |
| Exclusion drops exact T | The exclude branch was removed | `snapshot_visible_at_t(T, T, exclude_exact_t=True)` stayed true. The exclude assemble returned 55.5 instead of 11. |
| After T is out | The `<= T` check was skipped | A snapshot one microsecond after T returned true. |
| Window end is inside | `value <= window.end` changed to `value < window.end` | `date_in_windows` on 2026-03-22 returned false. The reversed-window test failed. |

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
- Do not add a tip-admission flag for props. The measured stamps are at T, not at tip. If `exact_t_is_load_bearing` is true on the real export, a follow-up can check whether an exactly-T stamp is a fetch time. `--exclude-props-at-T` stays off until that check.
- Do not tune arm (b). Official injury rows currently have no player ids.
- Do not flip the production baseline or the placeholder flag from this JSON. `both_placeholder` is never the selected arm.
