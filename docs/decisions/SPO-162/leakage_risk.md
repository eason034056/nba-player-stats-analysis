# SPO-162 — Leakage risks

## The cutoff

Train dates are on or before the cutoff. Validation dates are strictly after it. A 2024-25 regular-season pregame row after the cutoff raises, so that season cannot leak into validation by a bad cutoff. Season 2026-27 raises if it is in the file. It is not used for training, selection, or validation.

The last-10 columns are built from earlier games only, inside `build_dataset`. The trainer does not recompute them and does not subtract another 3 hours from `as_of`.

## Prop lines use the game-odds clock

`asof.py` only builds T. It does not compare timestamps. Game odds use `row_is_visible`: `snapshot_at <= T`. Exactly T is in. The prop feature uses `line_visible_at_t`, which is the same comparison. A snapshot after T is out, including a stamp at tip.

The data owner, on 2026-12-02, confirmed that an exactly-T prop stamp is the vendor's own placeholder `opened_at` (tip minus 3 hours). It means first seen by T, not a real opener. Real prop openers exist only for regular-season games dated 2026-01-27 through 2026-03-22, and for playoff games dated 2026-06-03 through 2026-06-13. Playoffs are out of scope. Everything else in 2024-25 and 2025-26 is placeholder-stamped.

`--exclude-props-at-T` defaults off. On drops the equal instant everywhere, including inside the real-opener window. The scoring cut for prop arms is the window, not that flag. `--real-opener-window` defaults to `2026-01-27:2026-03-22`, inclusive, on the same `date` column the split uses. The source of that list is the data owner, 2026-12-02.

Measured aggregates, not player rows: 2024-25 prop openers are 556,027 at exactly T. 2025-26 prop openers are 404,806 at exactly T, 158,360 strictly before T, 663 between T and tip, and 0 at or after tip. Game-odds openers are the rows stamped at tip. The placeholder flag can admit those game-odds rows. It does not admit prop rows.

There is no tolerance. `placeholder_opener_admitted` returns false for `player_prop_snapshots`. This change does not add a prop exception.

## The placeholder arm can leak

Arm `both_placeholder` reads game odds from an export built with `--admit-placeholder-openers`. That flag can keep an opening game-odds row whose `snapshot_at` equals the real tip. Tip is 3 hours after T. A stamp at tip can be a placeholder for a missing open time, or it can be a line that was posted after T. A lower error on that arm is not proof the line was known at T.

The recommendation rule never selects `both_placeholder`. A ticket is opened only when the real-opener subset has at least 8 game dates and the arm beats `both` there. The flag stays off. That is the same caution as `docs/decisions/SPO-161/leakage_risk.md`.

## Exactly-T props and the extra arm

Arm `both_exclude_exact_t` reads prop lines from the export that drops exact T. It is scored on the full validation and on the real-opener subset. It is never the selected baseline. A ticket flag is set only when the subset has at least 8 game dates and the arm beats `both` there. The flag stays off.

Full-validation error on placeholder-stamped props is secondary. If the real-opener subset has fewer than 8 game dates, the prop arms are not measurable.

A tip-admission flag for props is the wrong follow-up. The measured prop stamps are not at tip. The exactly-T stamp is a confirmed placeholder.

## What the output is allowed to contain

The JSON and the Markdown report are aggregates: row counts, shares, MAE, pinball, Brier, and intervals. They do not contain player ids, player rows, or a database URL. Do not commit a Parquet export or an official injury PDF.
