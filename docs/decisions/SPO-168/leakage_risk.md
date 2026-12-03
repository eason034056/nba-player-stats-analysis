# SPO-168 leakage risks

The trainer reads an export. It does not open a database. The risks below are about what that export is allowed to contain, and what this code does when a bad row shows up.

## 2026-27 is not read

BDL season 2026 is the 2026-27 season. Games on or after 2026-10-01 belong to that season. `split_multiseason` raises when either signal is present. The row is not dropped into an unused bucket, and it is not trained or scored.

`assert_multiseason_line_free_span` raises when an export span is anything other than 2020 through 2025. The trainer does not call that function. It calls `assert_frame_season_span` on the seasons present in the frame. `export_dataset` calls neither function. The existing injury-clock tests still assemble one 2026 row. The split raises again if a 2026-27 row is already in the file.

## The line is not a feature

The matrix is built from `line_free_feature_names` only. That list is box-score form plus injury columns. The guard rejects a prop line, an opening game-odds column, a price, a vig, an implied probability, a line-movement field, a post-tip box score, and a label.

A prop column may remain on the export so the prediction record can store `evaluation_line`. The copy happens after the matrix is built. The fit never receives that column. Book quotes are copied the same way, and only so the pick scorer can price a bet from books that posted that exact line. `line_free` denies `prop_book_quotes_*`. A line no book posted is skipped and counted. The stored American price is not used.

T is still tip minus 3 hours, from the export. Same-day and later games stay out of the form windows under the existing prior-date rule. This split does not add a second clock.

## Time order

Train is seasons 2020 through 2023. Validation is 2024. The test is 2025. A season integer before 2020 is ignored before the date map and before the regular-season window, so a 2019 row never aborts the split. From 2020 on, a date has to fall inside the season named by the season integer. October through December use that calendar year. January through June use the previous October. 2021-07-01 through 2021-07-31 belong to 2020-21, so a Finals row can be dropped as a playoff. August, September, and any other July still raise.

A `regular_season` label also has to fall inside that season's NBA.com regular-season window. Both ends are inclusive. Play-in and Finals dates are outside it, and a regular_season label on those dates is rejected. The windows are 2020-12-22 through 2021-05-16, 2021-10-19 through 2022-04-10, 2022-10-18 through 2023-04-09, 2023-10-24 through 2024-04-14, 2024-10-22 through 2025-04-13, and 2025-10-21 through 2026-04-12. July 2021 is the 2020-21 Finals, so that label still names the Finals.

NBA Cup championship dates are inside those windows and still do not count in the standings: 2023-12-09 (train), 2024-12-17 (validation), and 2025-12-16 (test). A `regular_season` label on one of those dates is left out and counted in provenance. Quarterfinals and semifinals are other dates and stay. Basketball-Reference and ESPN show the Cup final was the only NBA game on each of those three dates. Events that sit on the same UTC day are the previous US evening. Keying the drop on the date is safe for these three seasons: it drops only the final.

For each fold, the latest training date is strictly before the earliest score date. The test fold trains on 2020-21 through 2023-24 only. It does not add 2024-25, so the season used to choose settings is not also inside the test fit.

Playoffs and rows whose `info_source` is not `pregame` are counted and left out. A stand-in row is built from information that is not the pregame report. Training on it would leak that source into the fit.

## Placeholder lines

Real openers for the regular season are 2026-01-27 through 2026-03-22. Real openers for the playoffs are 2026-06-03 through 2026-06-13. The playoff dates are real and out of scope, because this model is regular season only.

Every other prop stamp in 2024-25 and 2025-26 is a placeholder, first seen by T. Using a placeholder as if it were the opener makes the edge `prediction - line` look like a number the bettor could have had. The prediction record labels the class. Primary pick evaluation uses the real-opener dates only. Placeholder dates are secondary. 2024-25 is validation, so its lines are placeholders, and they are not a test result.

Choosing the margin `m` on 2024-25 means choosing it on placeholder lines. That is a limit of this split. The test season is not used to choose `m` again.

## Injury coverage

Official injury rows for 2020-21 through 2023-24 are being backfilled by the backend work in SPO-167. Player ids on those rows are not matched yet. Until both of those are in the export, an injury feature on those seasons is missing or attached to the wrong player.

`injury_coverage_by_season` reports, for each season in a fold, the share of rows with any official injury value. A zero counts as a value. A null does not. This PR does not run that function on a real export, so this file has no coverage number.

The real run waits for that backfill and for the player-id match. A fit before that is a box-score fit on the seasons where the injury columns are entirely missing. The existing rule drops an all-missing training column. The provenance lists those dropped columns. Do not read a missing injury column as "the player is healthy."

The deny check is case-folded. It blocks this branch's names and the other line-free list, including `closing_*`, `price`, and `Opening_Total`, and any name that contains `odds`, `moneyline`, or `vig`. `home_score` stays out. It is the final score of the current game, not a lagged stat. The lagged stats are the last-5 and last-10 means. Those means are built from games dated before the target, so the current game is not inside `pts_last_10`.
