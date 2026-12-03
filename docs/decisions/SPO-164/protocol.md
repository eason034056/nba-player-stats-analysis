# SPO-164 — Edge versus the prop line

This study asks whether a stat prediction that never sees the betting line can beat that line as a bet. It does not open a database. Real numbers stay in `results.md` under PENDING until the same command is run on a local export.

The branch name stays `feature/SPO-164-residual-vs-line`. The method in this file is edge versus the line.

## Design change

The original plan regressed `actual - line` and would have trained with line-aware features. The owner ruled, on 2026-12-03, that the betting line must not be a training input in any form. That rules out the prop line, any feature derived from the line (a missing-line flag, line movement, implied probability, vig), and game odds (spreads, totals, implied points). It also rules out a target built from the line, so `actual - line` is not the target.

The target is now the actual stat. The features are box-score columns and injury columns only. The line is used only when a prediction is turned into a bet and when that bet is scored. The edge is `prediction - line` at T. The pick is over when the edge is above `+m`, and under when the edge is below `-m`.

## What another study can import

Two pieces are public so a later study can call them without copying the rules. This study does not add a multi-season split. Seasons before 2024 are not trained on here.

- `app.ml.line_free.line_free_feature_names` is the only feature list. `assert_line_free_features` raises if a name is outside that list or is a line, a price, or a game-odds column.
- `app.ml.edge_picks.evaluate_edge_picks` scores one market. The frame must have `game_date`, `prediction`, `line`, `actual`, `over_price`, and `under_price`. Pass `train_mask` to choose `m` on the training rows only. Pass `margin` when `m` is already chosen. `choose_margin`, `assign_picks`, and `summarize_picks` are the same rules split apart for a walk-forward.

## Split

Regime (a) uses `split_two_seasons` unchanged, except every row must have `league == "nba"`. The cutoff is `2026-01-15`.

- Train: season 2024, regular season, `info_source=pregame`, plus season 2025, regular season, `pregame`, on or before the cutoff.
- Validation: season 2025, regular season, `pregame`, strictly after the cutoff.
- Season 2026 (2026-27) raises. It is not dropped quietly.
- A non-`nba` league raises. It is not dropped quietly.

The model used for validation predictions is fit on every training row. The line is not an input, so a training row does not need a line. The margin for this split is chosen on the later training dates only, after a temporary fit on the earlier dates. Validation dates are not used to choose it. Scoring keeps validation rows that have a line a book posted and an actual. The same frozen margin is then scored again on the real-opener subset, game dates `2026-01-27` through `2026-03-22`, both ends inclusive. That subset is reported on its own. It does not decide `eligible`. Those training dates are on or before the cutoff, so they are before the real-opener window.

## Walk-forward

Regime (b) refits once per week inside the real-opener window. Weeks are seven-day blocks starting `2026-01-27`. The first week is training history for later weeks. It is not a test week.

For a test week that starts on day D:

- The stat model trains on every regular-season `pregame` row from seasons 2024 and 2025 whose game date is strictly before D. Dates before the window are included. The line is not a column in that fit.
- The margin is chosen on the later part of the training dates, not on the rows the temporary model was fit on, and not on the test week. See Margin. Placeholder lines from before `2026-01-27` do not pick the walk-forward `m`.
- The stat model is then refit on every training date. The test rows are the week itself. A test date is never a training date. The scored rows are the test rows that have a line a book actually posted.
- Empty weeks are skipped.

Picks from those test weeks are pooled. That pool is the real-opener score this study uses for eligibility. Rows after `2026-03-22` are not in the pool.

## Features and target

`line_free_feature_names` is `is_home`, the count columns, the last-5 and last-10 form columns, the absence columns (`team_missing_minutes`, `team_missing_share_<market>`, `opp_missing_minutes`), the official count columns, and `player_injury_p_out` mapped from `player_injury_status`.

The fitter calls `assert_line_free_features` on that list and again on the columns that survive the all-missing drop. A column that is missing on every training row is dropped. The drop uses training rows only.

The target for each sum market is `y_<market>`, the actual stat. Histogram gradient boosting uses the same hyperparameters as `fit_baseline` (`min_samples_leaf` 20, early stopping off). There is no search. Double-double and triple-double are not fit. Blocks are fit when labels exist, and they are scored only when a line exists.

## Margin

The margin is chosen per market, and it is not chosen on the rows the model was fit on. A shared grid of `0`, `0.5`, and `1` stat point is not used. Steals and points do not share a unit.

For one fold, or for the SPO-162 training block:

- Sort the unique training dates. The earliest 80 percent, using `floor`, fit a temporary model. The later dates, about 20 percent, are held out. One date cannot be split, so the margin stays `0`. Two or more dates always leave at least one date held out.
- The scale is that temporary model's training-set residual SD: the sample standard deviation of `actual - prediction` on the early dates, for that market. The grid is `0`, `0.5`, and `1` times that SD. A missing or zero SD leaves the grid at `0` only.
- The same selection rule as before scores that grid on the held-out dates only. The highest ROI wins. A tie goes to the higher hit rate, then to the smaller margin. A grid value with no priced, non-push pick is skipped. If every value is skipped, the margin is `0`.
- For a walk-forward week, the held-out dates must also sit inside the real-opener window. A date before `2026-01-27` does not pick that week's margin. A test date is never in the fit part or the held-out part.
- If a margin was chosen and the multiple is `0` or `1`, the output sets `hit_grid_edge` true. The chosen margin, the SD, and the grid are stored per fold and market. An empty held-out slice does not choose a margin. The margin stays `0`, `margin_chosen` is false, and `hit_grid_edge` is false because no grid point was scored.
- The model that scores the test dates is a new fit on the full training window. The test rows are scored only at that frozen margin. They are not scored at the other grid values.

Over when `prediction - line > m`. Under when `prediction - line < -m`. An edge that lands on `m` is not a pick.

## Scoring

A result equal to the line is a push. Pushes are left out of the hit rate and out of the ROI. The hit rate is wins divided by wins plus losses.

ROI uses the posted American price for the side that was bet, stake of 1. A price of `-110` wins `100/110` and loses `1`. A missing price, or a price whose absolute value is below 100, does not enter the ROI. The pick still counts for the hit rate. `n_picks` is the number of non-push picks. `n_dates` is the number of distinct game dates among those picks.

Each sum market also gets an always-over baseline and an always-under baseline on the same lined rows. Those baselines do not use the model.

MAE of the prediction, the line, and the raw last-10 mean are secondary, and they use the same rows: rows whose line is finite. The last-10 value is the export column `<stat>_last_10`. A combo market adds those columns. It does not fall back to last-5. An unlined row is left out of all three. When any last-10 value is finite, a lined row whose last-10 is missing is left out of all three as well. When every last-10 is missing, the prediction and the line still use the lined rows, and the last-10 mean is null. The correlation between the prediction and the line is a diagnostic. A constant prediction has no correlation and is stored as null. It is not treated as 1.

## Bootstrap and eligibility

Intervals are a date-clustered bootstrap. Rows that share a game date are one cluster. `B = 2000`. Seed `164`. The generator restarts from that seed for every interval. The 95% interval is the 2.5 and 97.5 percentiles (`numpy` linear). One cluster makes the interval equal the point. Draws are not stored.

The break-even hit rate is `0.524` (52.4% at `-110`). The exact `-110` fraction is `110/210`, about `0.5238`. The gate uses `0.524`.

A market is eligible only when all four are true on the walk-forward pool:

- the hit-rate interval starts above `0.524`
- the ROI interval starts above `0`
- at least 30 distinct game dates
- at least 200 non-push picks

Anything else is ineligible, including blocks, double-double, and triple-double when they have no scored line, and any market whose ROI interval is missing.

Holm adjustment is applied across sum markets that have a finite one-sided bootstrap p-value, separately for hit rate (`H0: hit rate <= 0.524`) and for ROI (`H0: ROI <= 0`). Raw intervals and adjusted p-values are both reported. The adjusted p-values do not flip `eligible`. A market with no picks is left out of the Holm family and stays ineligible.

`eligible` in the `--eligibility-out` file is this rule and no other rule. The file is a candidate. It is not `data/model_eligibility.json`.

## Injury coverage

The fit may include injury columns. The history database's injury rows do not have player ids yet, so those columns may be almost empty. The command reports the share of rows with a stored injury value. A stored zero counts. A null does not. `injury_report_missing` by itself does not. `player_injury_p_out` of 0, which is Available, counts. That share is coverage. It is not an injury effect, and this study does not claim one.

## Prices in the export

`--include-prop-prices` defaults off. Off does not read prices and does not change the default column list. On requires `--include-prop-lines` and appends `prop_over_odds_<market>`, `prop_under_odds_<market>`, and `prop_book_quotes_<market>`. A snapshot counts when `snapshot_at <= T`, the same comparison as the line. Exactly T is in. A later snapshot is out.

`median_prop_prices_at_t` is unchanged. It still takes the median of the raw American numbers across books, whatever line each book posted. Services, routes, and daily picks do not call it. The edge study does not use that median for ROI.

The study prices a pick with `prices_at_posted_line`. Only books that posted the exact bet line are kept. Each book's American price is turned into an implied probability, the median of those probabilities is taken, and that median is turned back into American odds. Those probabilities still include the book's vig. This is not a no-vig price. Two sides at `-110` stay `-110`. A line that no book posted is not a pick. The skip is counted per market as `unposted_line_skips`. The quote JSON is not a feature.

## What this file does not do

It does not change a production default. It does not train on 2020-21 or any season before 2024. It does not add a second split for those seasons. It does not evaluate 2026-27. It does not commit a Parquet file or a player-level row.
