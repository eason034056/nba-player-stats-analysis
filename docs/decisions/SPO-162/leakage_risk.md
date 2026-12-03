# SPO-162 — Leakage risks

## The cutoff

Train dates are on or before the cutoff. Validation dates are strictly after it. A 2024-25 regular-season pregame row after the cutoff raises, so that season cannot leak into validation by a bad cutoff. Season 2026-27 raises if it is in the file. It is not used for training, selection, or validation.

The last-10 columns are built from earlier games only, inside `build_dataset`. The trainer does not recompute them and does not subtract another 3 hours from `as_of`.

## Prop lines are stricter than grading

The grade helper `line_visible_at_t` keeps a snapshot at exactly T (`snapshot_at <= T`). A prop **feature** needs `snapshot_at < T`. Exactly T is out. A stamp at tip (T plus 3 hours) is out.

There is no tolerance. The placeholder-opener flag is not an argument of the prop filter. `placeholder_opener_admitted` already returns false for `player_prop_snapshots`. This change does not add a prop exception.

On the real database, the known fact is that every 2024-25 prop opener, and about 405k of about 564k 2025-26 prop openers, are stamped exactly at tip. The strict filter drops those. A low prop-line share is a measurement, not a reason to relax the filter inside this ticket.

## The placeholder arm can leak

Arm `both_placeholder` reads game odds from an export built with `--admit-placeholder-openers`. That flag can keep an opening game-odds row whose `snapshot_at` equals the real tip. Tip is 3 hours after T. A stamp at tip can be a placeholder for a missing open time, or it can be a line that was posted after T. A lower error on that arm is not proof the line was known at T.

The recommendation rule never selects `both_placeholder`. If it beats `both`, the JSON says a follow-up ticket is needed and the flag stays off. That is the same caution as `docs/decisions/SPO-161/leakage_risk.md`.

## What would make a prop exception unsafe

A prop equivalent of the placeholder flag would admit tip-stamped prop lines as if they were known at T. That is future information when the stamp is a real post time. This study only measures how many rows survive the strict filter. It does not add the exception. Whether that ticket is worth writing is the 0.20 rule in `protocol.md`.

## What the output is allowed to contain

The JSON and the Markdown report are aggregates: row counts, shares, MAE, pinball, Brier, and intervals. They do not contain player ids, player rows, or a database URL. Do not commit a Parquet export or an official injury PDF.
