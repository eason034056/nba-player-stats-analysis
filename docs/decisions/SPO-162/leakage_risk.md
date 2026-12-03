# SPO-162 — Leakage risks

## The cutoff

Train dates are on or before the cutoff. Validation dates are strictly after it. A 2024-25 regular-season pregame row after the cutoff raises, so that season cannot leak into validation by a bad cutoff. Season 2026-27 raises if it is in the file. It is not used for training, selection, or validation.

The last-10 columns are built from earlier games only, inside `build_dataset`. The trainer does not recompute them and does not subtract another 3 hours from `as_of`.

## Prop lines use the game-odds clock

`asof.py` only builds T. It does not compare timestamps. Game odds use `row_is_visible`: `snapshot_at <= T`. Exactly T is in. The prop feature uses `line_visible_at_t`, which is the same comparison. A snapshot after T is out, including a stamp at tip.

`--exclude-props-at-T` defaults off. On drops the equal instant. That flag exists because an exactly-T stamp may be the time the row was fetched, not the time a book posted the line. Those stamps are unverified. A lower error after dropping them is not proof the kept lines were known earlier, and a lower error while keeping them is not proof the stamp is a real open time.

Measured aggregates, not player rows: 2024-25 prop openers are 556,027 at exactly T. 2025-26 prop openers are 404,806 at exactly T, 158,360 strictly before T, 663 between T and tip, and 0 at or after tip. Game-odds openers are the rows stamped at tip. The placeholder flag can admit those game-odds rows. It does not admit prop rows.

There is no tolerance. `placeholder_opener_admitted` returns false for `player_prop_snapshots`. This change does not add a prop exception.

## The placeholder arm can leak

Arm `both_placeholder` reads game odds from an export built with `--admit-placeholder-openers`. That flag can keep an opening game-odds row whose `snapshot_at` equals the real tip. Tip is 3 hours after T. A stamp at tip can be a placeholder for a missing open time, or it can be a line that was posted after T. A lower error on that arm is not proof the line was known at T.

The recommendation rule never selects `both_placeholder`. If it beats `both`, the JSON says a follow-up ticket is needed and the flag stays off. That is the same caution as `docs/decisions/SPO-161/leakage_risk.md`.

## Exactly-T props and the extra arm

Arm `both_exclude_exact_t` reads prop lines from the export that drops exact T. It is scored. It is never the selected baseline. If it beats `both`, the JSON sets `exclude_exact_t_needs_ticket` and the flag stays off.

A tip-admission flag for props is the wrong follow-up. The measured prop stamps are not at tip. The open question is whether the exactly-T stamp is a real opener.

## What the output is allowed to contain

The JSON and the Markdown report are aggregates: row counts, shares, MAE, pinball, Brier, and intervals. They do not contain player ids, player rows, or a database URL. Do not commit a Parquet export or an official injury PDF.
