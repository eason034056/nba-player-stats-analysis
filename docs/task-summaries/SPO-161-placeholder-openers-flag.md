# SPO-161 — Placeholder-era game-odds openers

- **Ticket:** SPO-161
- **Branch:** `feature/SPO-161-placeholder-openers-flag`
- **Base:** `dev`
- **Stacked on:** PR #139 (`feature/SPO-155-injury-feature-ablation` at `a6da92b`). Merge this after #139. Do not merge it first.

## Design (written before the code)

T is still tip minus `--hours-before-tip` (default 3), from `prediction_instant`. The flag does not move T. It is a second look at one kind of row, after the strict `snapshot_at <= T` check has already said no.

**Types**

- `admit_placeholder_openers: bool`, default `False`.
- `placeholder_era_before: datetime.date`. A game is in the placeholder era only when `games.date` is strictly before this day. That check uses the game date, not the tip's UTC day: a 22:00 America/New_York tip on 2025-12-31 is 03:00 UTC on 2026-01-01 and is still inside a 2026-01-01 cutoff. The documented default is `2026-01-01`. It is not a measured date (see Evidence). Passing no date uses that default and records `era_source = documented_default`. The low-level check raises `ValueError` if the flag is on and the date is missing, so a caller cannot turn the flag on and silently invent a cutoff.
- Tip match: `snapshot_at` and `games.datetime_utc` are the same UTC instant. Tolerance is `timedelta(0)` (`tip_tolerance_seconds = 0`). One microsecond later is out. A NULL tip is not a tip, so the flag does not admit that game. The midnight fallback in `asof.py` is T, not a tip, and it is not used as one.
- Source is hard-coded to `game_odds_snapshots` and `snapshot_kind = opening`. `player_prop_snapshots` returns false from `placeholder_opener_admitted` even when the timestamps match. `line_visible_at_t` is not given the flag.

**Flag plumbing**

1. CLI `python -m app.ml.build_dataset` gains `--admit-placeholder-openers` (off unless set) and `--placeholder-era-before YYYY-MM-DD` (default filled in code as `2026-01-01`).
2. `export_dataset` passes both into `assemble_dataset`.
3. `assemble_dataset` passes the game's real `datetime_utc` (not T) and `games.date` into `opening_odds_features`.
4. `opening_odds_features` passes them into `opening_game_odds_visible`.
5. That function still computes the strict boolean first. If the flag is off, it returns that boolean and ignores the new arguments. If the flag is on and the strict check is false, it calls `placeholder_opener_admitted`.
6. Metadata key `placeholder_openers` records admit, tolerance, the era date, `era_source`, and `era_before_needs_confirmation: true`.

**Module layout**

- `backend/app/ml/placeholder_openers.py` — the exception rule and the metadata block. New.
- `backend/app/ml/ablation_openers.py` — `python -m app.ml.ablation_openers`. New. Imports the shared row set (`_naive_ready`, `row_keys`, `assert_same_scored_rows`, `assert_frame_allowed`, `split_dataset`), the metrics (`score_fitted_arm`, `score_naive_arm`, `fit_arm`), and `naive_last10` (`score_naive_arm`) from `ablation_injury.py` and `baseline.py`.
- Date-cluster bootstrap lives in `ablation_openers.py`. `ablation_injury.py` has no bootstrap function. The 5,000-draw note in `docs/decisions/SPO-155/ablation_results.md` is an independent check, not a helper. B defaults to 5000 so this tool uses the same draw count. `ablation_injury.py` is not edited.
- `sources.py` and `game_odds.py` take the new optional arguments. `build_dataset.py` is the only #139 file this change edits, and only to thread the flag. `load.py` SQL is unchanged: it already returns opening rows with a timestamp, and T stays in Python.

**Flag off**

The strict return happens before any placeholder call. Row values match a hand-written `snapshot_kind == opening and snapshot_at <= T` oracle. That is the byte-level comparison for the feature rows. The new metadata object is the provenance record; it does not change a column on the Parquet row.

## Evidence for the era cutoff

No measured cutoff is in `docs/decisions/SPO-138/data-model.md` or `docs/task-summaries/SPO-138k-ml-game-odds.md`.

- Game odds (`data-model.md`, `game_odds_snapshots`): `snapshot_at` is BDL `opened_at`. Opening coverage is measured from 2020-12-23. Nothing there says those openers are stamped at tip before a given day.
- Props (`data-model.md` §1.9, measured 2026-11-15, two games): `opened_at` equals tip minus 3 hours. That is `player_prop_snapshots`, not game odds. SPO-138k says not to treat game-odds openers as that probe.
- `docs/decisions/SPO-138/game-odds-opener-timing.md` is PENDING. It says the prop probe is not a measurement of `game_odds_snapshots`.

The CLI default `2026-01-01` is the ticket's "before roughly January 2026". Metadata marks it unconfirmed. Confirm it on the real backfill before trusting a flag-on export.

## Blast radius

| Caller | What it does | Flag off |
|---|---|---|
| `prediction_instant` (`asof.py`) | T = tip minus hours, or New York midnight | Not edited. Flag does not move T. |
| `row_is_visible` (`sources.py`) | `observed_at <= T`, or prior date | Body not edited. Stats and games still use prior date. |
| `opening_game_odds_visible` | Opening row and `snapshot_at <= T` | New arguments default off and return the strict boolean. |
| `opening_odds_features` (`game_odds.py`) | Median spread and total | Calls the same check. Default arguments leave the eligible books unchanged. |
| `assemble_dataset` / `build_dataset` CLI | Builds the row | Default does not pass admit. |
| `GAME_ODDS_SQL` (`load.py`) | Loads opening rows with a timestamp | Not edited. Still does not apply T in SQL. |
| `known_at` (`absence.py`) | Injury, lineup, official report at T | Not edited. |
| `line_visible_at_t` (`baseline.py`) | Prop line used only to grade | Not edited. A tip-stamped prop stays invisible at T. |
| `injury_weights.py` | Injury weights at T | Not edited. |
| `train_baseline.py`, `ablation_injury.py` | Read finished columns | Not edited. They do not re-apply T. |

## Summary

Opening game-odds rows that BDL stamped exactly at tip-off can be treated as pregame, only when a flag is on, only before an era date, and only for `game_odds_snapshots`. The flag defaults off. Prop odds stay ineligible as features. `python -m app.ml.ablation_openers` scores `strict`, `flag_on`, and `naive_last10` on one shared row set and writes aggregate JSON and Markdown.

Real-database numbers are not in this change. `docs/decisions/SPO-161/ablation_results.md` is a one-line placeholder.

## Changes

| Area | Files | Change |
|---|---|---|
| Rule | `backend/app/ml/placeholder_openers.py` | New. Exact-at-tip exception, tolerance 0, era date, metadata block. |
| Gate | `backend/app/ml/sources.py` | `opening_game_odds_visible` grows optional arguments. Default returns the old boolean. |
| Join | `backend/app/ml/game_odds.py` | `opening_odds_features` passes the flag through. |
| Export | `backend/app/ml/build_dataset.py` | CLI flags and the metadata block. This is the only file that #139 also touches. |
| Ablation | `backend/app/ml/ablation_openers.py` | New CLI. Three arms, shared rows, MAE / Brier, date-cluster bootstrap. |
| Tests | `backend/tests/test_spo161_placeholder_openers.py`, `test_spo161_placeholder_openers_db.py`, `test_spo161_qa_pr142.py`, `tests/spo161_rows.py` | Synthetic rows only. The DB test uses the scratch database. The QA file pins the flag-off hash, the bootstrap seed, and each named raise. |
| Docs | `docs/decisions/SPO-161/leakage_risk.md`, `ablation_protocol.md`, `ablation_results.md` | Risk, protocol, and a one-line results placeholder. |

`ablation_injury.py`, `asof.py`, `load.py`, `features.py`, `baseline.py`, `absence.py`, and `docs/progress.md` are not edited.

## Why

Under the strict rule, an opener whose `snapshot_at` is the tip is three hours after T, so it is dropped. If BDL wrote that timestamp as a placeholder for "we do not have a real open time" on older games, the 2024-25 game-odds columns are empty for a reason that is not "the line was posted after T". The flag is the narrow way to test that idea. It stays off because a stamp at tip can also be a late line, and a late line carries information that a bettor at T did not have.

## Tests

Fixtures only. No live API and no player-level file is committed.

- Flag off matches a hand-written `snapshot_at <= T` oracle, and it matches calling the feature builder with no new arguments.
- Flag on keeps an opening game-odds row only when the UTC timestamp equals the real tip (tolerance 0) and `games.date` is strictly before the era date. One microsecond off, a closing or live row, a NULL tip, and a game on or after the cutoff stay out. A row already at T on a later game stays in.
- `player_prop_snapshots` is never admitted. `line_visible_at_t` is unchanged.
- The ablation fixture excludes its two 2026-27 rows. The bootstrap repeats with the same seed, clusters on the game date, and a missing column raises `OpenerAblationError` (the CLI prints that message, not a `KeyError` traceback).
- The database test seeds two games on a scratch database and runs `build_dataset` three times.

Backend suite, after `requirements.txt` and `requirements-test.txt` (`reportlab` is test-only; without it, seven injury-PDF modules fail to collect): **2098 passed, 17 skipped, 4 xfailed**. `DATABASE_URL` was set explicitly to a throwaway Postgres 16 (`postgres:16-alpine`) on `127.0.0.1:5441`, not `5434`. The URL used trust authentication, so it had no password, and it is not written here. `psql` 16 is on `PATH`. Without it, 34 migrate-verify tests skip and the uuid xfail is skipped too, which is the earlier 2051 / 52 / 3 count. `TestVpcIdConsole` is `skipif` when `terraform` is not on `PATH`. It is not an xfail. Terraform is not installed here, and those three tests are part of the 17 skips. The 13 checks in `test_spo161_qa_pr142.py` are included in the 2098.

## Commands

```
python -m app.ml.build_dataset \
  --dsn-env ML_DATABASE_URL \
  --seasons 2023:2025 \
  --hours-before-tip 3 \
  --out <strict.parquet>

python -m app.ml.build_dataset \
  --dsn-env ML_DATABASE_URL \
  --seasons 2023:2025 \
  --hours-before-tip 3 \
  --admit-placeholder-openers \
  --placeholder-era-before 2026-01-01 \
  --out <flag-on.parquet>

DATABASE_URL="" python -m app.ml.ablation_openers \
  --strict-dataset <strict.parquet> \
  --flag-on-dataset <flag-on.parquet> \
  --out <ablation.json> \
  --report <ablation.md>
```

Keep the DSN in `ML_DATABASE_URL`. Do not print it. Do not point either command at `127.0.0.1:5434`. Do not commit the Parquet or any player row. `--placeholder-era-before` defaults to `2026-01-01` when omitted; that default is unconfirmed.

## pstack steps

1. **Workflow — read, then design.** Read `asof.py`, `sources.py`, `game_odds.py`, `build_dataset.py`, `load.py`, and the SPO-138 / SPO-138k / SPO-155 docs before editing. The design section above is that note.
2. **Blast radius.** The table above. Flag off does not change those callers.
3. **Prove it works.** Ran. See Commands run below. Backend suite, with `psql` on PATH: 2098 passed, 17 skipped, 4 xfailed. The earlier 2051 / 52 / 3 count was this machine without `psql`. `TestVpcIdConsole` is skipped when terraform is absent, not xfailed.
4. **Mutation check.** Ran. See Mutation check below. The gate was restored before the suite.

## Commands run

From `backend/`, on a scratch database seeded with one 2025-12-20 game whose only opener is stamped at tip (spread -3, total 210), one 2026-01-20 game with a book at T (spread -4, total 220) and a second book at tip (spread -99), and a tip-stamped prop line of 17.5. The DSN stayed in `ML_DATABASE_URL` and was not printed.

```
python -m app.ml.build_dataset --dsn-env ML_DATABASE_URL --seasons 2025:2025 --out <strict.parquet>
python -m app.ml.build_dataset --dsn-env ML_DATABASE_URL --seasons 2025:2025 --admit-placeholder-openers --out <flag_on.parquet>
```

```
wrote 2 rows to <strict.parquet>
wrote 2 rows to <flag_on.parquet>
strict  admit=False era=2026-01-01 confirm=True  dec20 books=0 spread=None   jan20 books=1 spread=-4 total=220
flag_on admit=True  era=2026-01-01 confirm=True  dec20 books=1 spread=-3 total=210  jan20 books=1 spread=-4 total=220
```

The January game does not pick up the -99 tip line. The 17.5 prop line is not an odds feature.

Synthetic ablation, still from `backend/`. The JSON files were written under `/tmp` and are not committed.

```
DATABASE_URL="" python -m tests.spo161_rows /tmp/spo161
DATABASE_URL="" python -m app.ml.ablation_openers \
  --strict-dataset /tmp/spo161/strict.json \
  --flag-on-dataset /tmp/spo161/flag_on.json \
  --out /tmp/spo161/ablation.json \
  --report /tmp/spo161/ablation.md
```

```
keep-off: flag_on does not have a lower error than strict on every market with a 95% CI entirely below 0. The flag stays off.
Coverage: 20 of 36 validation rows gain a game-odds feature under the flag.
Shared scored rows: 36. Season 2026-27 rows in the files: 2. Used for training or selection: False.
Bootstrap: 5000 draws, seed 158, clusters on game date (18 dates).
player_points MAE: flag_on 6.667, strict 15.0, naive_last10 15.0.
flag_on minus strict: -8.333 (95% CI -11.666 to -5.000).
reading: no_clean_gain. recommendation_code: keep_off.
```

The JSON and the Markdown do not contain the fixture player id.

## Mutation check

In `opening_game_odds_visible`, the early return was changed so a failed strict check continued into the placeholder rule even when the flag was off, and a missing era date was filled with `2026-01-01`. Then:

```
DATABASE_URL="" python -m pytest tests/test_spo161_placeholder_openers.py::test_flag_off_matches_the_strict_rule_and_the_call_without_the_flag
```

That test failed:

```
AssertionError: assert True is False
opening_game_odds_visible(..., admit_placeholder_openers=False,
    snapshot_at=2025-12-20 00:30 UTC, as_of=2025-12-19 21:30 UTC, tip=2025-12-20 00:30 UTC)
```

Flag off had admitted an opener stamped exactly at tip. The original line was restored:

```
if not admit_placeholder_openers or strict:
    return strict
```

The eight in-memory SPO-161 tests passed again after the restore, and then the full suite passed.

## Follow-ups

- [ ] Run `docs/decisions/SPO-138/game-odds-opener-timing.sql` on the SPO-138 backfill. Replace the unconfirmed `2026-01-01` only if that measurement shows a real change in `(snapshot_at - tip)`.
- [ ] Re-run `python -m app.ml.ablation_openers` on those exports. Put the aggregate in `ablation_results.md` only after Eason's OK. Leave the flag off until then.
