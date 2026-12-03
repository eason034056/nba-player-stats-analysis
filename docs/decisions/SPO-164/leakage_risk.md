# SPO-164 — Leakage risks

## The line is not a training input

The owner ruled, on 2026-12-03, that the betting line must not enter training. The original plan, a residual target of `actual - line`, is not used. A residual still teaches the model against the line.

The target is the actual stat. The only feature list is `line_free_feature_names`. That list is box-score form and injury columns. It has no prop line, no over or under price, no vig, no implied probability, no line movement, no missing-line flag, and no game odds. Game odds include the spread, the total, and implied team points.

`assert_line_free_features` runs on the list and on the columns the fit keeps. A name outside the list, or a denied line or odds name, raises before any tree is fit. The export can still contain those columns. The fitter does not pass them into the matrix.

The correlation between the prediction and the line is reported because a model that copied the line would move with it. The correlation is not a feature and it is not used to pick the margin or the eligible flag.

## Where the line is allowed

The line and the two posted prices are read only after the prediction exists. The edge is `prediction - line`. The margin is chosen on the later training dates, after a temporary fit on the earlier dates. The rows that fit that temporary model do not choose the margin. A test date does not choose it either. Only the test period counts for eligibility.

Regime (a) uses the SPO-162 training rows. Those dates are on or before `2026-01-15`, which is before the real-opener window, so those lines are the vendor's first-seen-by-T stamps, not real openers. The later slice of those dates chooses the reported margin. They are not columns in the matrix.

Regime (b) fits the scoring model on every allowed row dated before the test week, including dates before the window. The margin for that week uses the later training dates that also sit inside `2026-01-27` through `2026-03-22`. Placeholder lines do not choose the walk-forward margin. Each test week starts strictly after its training dates. A row is never in both roles for the same week. A pick is priced only from books that posted that exact line. A median line nobody posted is skipped.

Scoring uses a line that the export built with `snapshot_at <= T`. This command does not re-read `snapshot_at`. A line that was written into the file by a different rule would be trusted. The export rule is the one in `prop_lines.snapshot_visible_at_t`: exactly T is in, and a later stamp is out.

## The split

Train dates for regime (a) are on or before `2026-01-15`. Validation dates are strictly after it. Season 2026-27 raises if it is in the file. A league other than `nba` raises. Seasons before 2024 are not fit. This study does not add a multi-season splitter.

The walk-forward does not train on a date that belongs to its test week. The check is `train date < test week start`, and a second check raises if the latest training date is not strictly before the earliest test date.

## Injury columns may be empty

Injury rows in the history database do not have player ids yet, so `player_injury_p_out` and the absence columns may be null on almost every row. The command reports that coverage. A null injury column is dropped when it is null on every training row. Coverage is not evidence that injuries helped or hurt. This study does not claim an injury effect.

## What the output is allowed to contain

The JSON, the Markdown report, and the eligibility candidate are aggregates: counts, hit rate, ROI, intervals, correlation, MAE, and coverage. They do not contain player ids, player rows, or a database URL. Do not commit a Parquet export. Do not point a measurement at `127.0.0.1:5434`.
