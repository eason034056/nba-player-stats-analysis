# SPO-161 — Placeholder-opener ablation

Compare three arms on one shared row set. The production flag stays off. This ablation does not turn it on.

## Arms

| Arm | What it reads | Where those numbers come from |
|---|---|---|
| `strict` | The locked pregame feature list | Export built with the flag off. Tip-stamped openers are out. |
| `flag_on` | The same feature list | Export built with `--admit-placeholder-openers`. An opening game-odds row is also kept when `snapshot_at` equals the real tip (tolerance 0) and `games.date` is strictly before the era date. |
| `naive_last10` | No fit | Last-10 played mean, last-5 when last-10 is missing. Same helper as the SPO-155 ablation. Double-double and triple-double use the training positive rate. |

The two exports must be the same player-games. They may differ only on the game-odds columns. A difference anywhere else raises. Prop lines, if a `--lines` file is passed, are used only to grade. They are not features.

## Split

Train: season 2024 (2024-25), regular season, `info_source=pregame`.

Validation: season 2025 (2025-26), regular season, `info_source=pregame`.

Shared scored rows: validation rows where every catalog label is present and the naive exists for every sum market. `strict`, `flag_on`, and `naive_last10` are scored on that same set. A mismatch raises.

Season 2026 (2026-27) is excluded before the train and validation masks. A frame that still contains it in training or selection raises. It is not a training set.

## Metrics

Each market names the arm and the row count.

Sum markets (points through points-rebounds-assists): MAE.

Double-double and triple-double: Brier.

Coverage: a validation row gains a game-odds feature when any of `opening_spread_home`, `opening_total`, `team_implied_points`, or `opp_implied_points` is null on the strict row and not null on the flag-on row. The report counts that on the validation split and on the scored subset. It also counts rows that already have any of those values.

## Confidence interval

For each market, the tool reports `flag_on - strict` and `flag_on - naive_last10` on the per-row error (absolute error for MAE, squared error for Brier).

The interval is a paired cluster bootstrap. Rows that share a game date are one cluster. Each draw resamples the clusters with replacement and keeps every row of a chosen cluster. A cluster chosen twice is included twice. The point is the mean on the full scored set, not the mean of the draws. The 95% CI is the 2.5 and 97.5 percentiles (`numpy` `linear`).

B defaults to 5000, the same draw count as the SPO-155 independent check. The seed defaults to 158, the baseline seed. The same seed repeats the same interval. A negative number means `flag_on` has lower error.

The bootstrap is in `ablation_openers.py`. `ablation_injury.py` does not define one, and this change does not edit that file.

## Decision

The action is always `keep_off`.

- Any market whose `flag_on - strict` 95% CI is entirely above 0: reading `worse`. The flag made at least one market worse.
- Every market's CI is entirely below 0: reading `lower_error_on_every_market`. The flag still stays off. A gain can be leakage (see `leakage_risk.md`).
- Anything else, including a CI that touches 0: reading `no_clean_gain`.

The naive comparison is reported and does not pick the sentence. A tie is not a win. None of these sentences turns the flag on.

## Command

From `backend/`. The ablation does not open a database.

```
DATABASE_URL="" python -m app.ml.ablation_openers \
  --strict-dataset <strict.parquet> \
  --flag-on-dataset <flag-on.parquet> \
  --out <ablation.json> \
  --report <ablation.md>
```

`--placeholder-era-before` on this command is recorded in the output. It does not re-filter rows. The filter already happened in `build_dataset`. Omitted means `2026-01-01`, which needs confirmation on real data. Do not commit the Parquet, the JSON of player rows, or a DSN.
