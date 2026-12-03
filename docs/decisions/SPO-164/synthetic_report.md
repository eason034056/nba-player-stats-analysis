# SPO-164 edge versus the line

SYNTHETIC FIXTURE. These rows are made up. They are not real players and not a betting result.

The original plan regressed actual - line. The target is now the actual stat from box-score and injury features. The line is used only as edge = prediction - line at selection and scoring.

Break-even hit rate is 0.524 (52.4% at -110).
Bootstrap draws 2000, seed 164, clustered by game date.
Eligibility uses real_opener_walk_forward.
Rule: hit_rate_ci_low > 0.524 AND roi_ci_low > 0 AND n_dates >= 30 AND n_picks >= 200 on the walk-forward real-opener pool.

## Injury coverage

Injury rows in the history database do not have player ids yet, so these columns may be near-empty. The shares below are coverage only. They are not an injury effect.
Training rows with a stored injury value: 0 of 60. A stored zero counts. A missing-report flag alone does not.
Training rows with player_injury_p_out: 0.
No injury effect is claimed.

## Walk-forward (this sets eligible)

Test weeks scored: 2.
Each market's margin is 0, 0.5, or 1 times that market's training residual SD, chosen on the later training dates only. A test date is not used. A value on either end of that grid is marked.
player_points: margin 0.0000, grid edge True, unposted-line skips 0, hit rate 1.0000 [1.0000, 1.0000], ROI 0.9091 [0.9091, 0.9091], picks 20, dates 2, eligible False. Always-over hit rate 1.0000. Always-under hit rate 0.0000. Corr(prediction, line) 0.0000.
player_rebounds: margin 0.0000, grid edge True, unposted-line skips 0, hit rate 1.0000 [1.0000, 1.0000], ROI 0.9091 [0.9091, 0.9091], picks 20, dates 2, eligible False. Always-over hit rate 1.0000. Always-under hit rate 0.0000. Corr(prediction, line) 0.0000.
player_assists: margin 0.0000, grid edge True, unposted-line skips 0, hit rate 1.0000 [1.0000, 1.0000], ROI 0.9091 [0.9091, 0.9091], picks 20, dates 2, eligible False. Always-over hit rate 1.0000. Always-under hit rate 0.0000. Corr(prediction, line) 0.0000.
player_threes: margin 0.0000, grid edge True, unposted-line skips 0, hit rate 1.0000 [1.0000, 1.0000], ROI 0.9091 [0.9091, 0.9091], picks 20, dates 2, eligible False. Always-over hit rate 0.0000. Always-under hit rate 1.0000. Corr(prediction, line) null.
player_steals: margin 0.0000, grid edge True, unposted-line skips 0, hit rate 1.0000 [1.0000, 1.0000], ROI 0.9091 [0.9091, 0.9091], picks 20, dates 2, eligible False. Always-over hit rate 0.0000. Always-under hit rate 1.0000. Corr(prediction, line) null.
player_blocks: margin 0.0000, grid edge False, unposted-line skips 20, hit rate null [null, null], ROI null [null, null], picks 0, dates 0, eligible False. Always-over hit rate null. Always-under hit rate null. Corr(prediction, line) null.
player_points_rebounds: margin 0.0000, grid edge True, unposted-line skips 0, hit rate 1.0000 [1.0000, 1.0000], ROI 0.9091 [0.9091, 0.9091], picks 20, dates 2, eligible False. Always-over hit rate 1.0000. Always-under hit rate 0.0000. Corr(prediction, line) 0.0000.
player_points_assists: margin 0.0000, grid edge True, unposted-line skips 0, hit rate 1.0000 [1.0000, 1.0000], ROI 0.9091 [0.9091, 0.9091], picks 20, dates 2, eligible False. Always-over hit rate 1.0000. Always-under hit rate 0.0000. Corr(prediction, line) 0.0000.
player_rebounds_assists: margin 0.0000, grid edge True, unposted-line skips 0, hit rate 1.0000 [1.0000, 1.0000], ROI 0.9091 [0.9091, 0.9091], picks 20, dates 2, eligible False. Always-over hit rate 1.0000. Always-under hit rate 0.0000. Corr(prediction, line) 0.0000.
player_points_rebounds_assists: margin 0.0000, grid edge True, unposted-line skips 0, hit rate 1.0000 [1.0000, 1.0000], ROI 0.9091 [0.9091, 0.9091], picks 20, dates 2, eligible False. Always-over hit rate 1.0000. Always-under hit rate 0.0000. Corr(prediction, line) 0.0000.

## SPO-162 split, real-opener subset (reported, not the eligible flag)

player_points: margin 0.0, hit rate 1.0000, ROI 0.9091, picks 30, dates 3, corr 0.0000.
player_rebounds: margin 0.0, hit rate 1.0000, ROI 0.9091, picks 30, dates 3, corr 0.0000.
player_assists: margin 0.0, hit rate 1.0000, ROI 0.9091, picks 30, dates 3, corr 0.0000.
player_threes: margin 0.0, hit rate 1.0000, ROI 0.9091, picks 30, dates 3, corr null.
player_steals: margin 0.0, hit rate 1.0000, ROI 0.9091, picks 30, dates 3, corr null.
player_blocks: margin 0.0, hit rate null, ROI null, picks 0, dates 0, corr null.
player_points_rebounds: margin 0.0, hit rate 1.0000, ROI 0.9091, picks 30, dates 3, corr 0.0000.
player_points_assists: margin 0.0, hit rate 1.0000, ROI 0.9091, picks 30, dates 3, corr 0.0000.
player_rebounds_assists: margin 0.0, hit rate 1.0000, ROI 0.9091, picks 30, dates 3, corr 0.0000.
player_points_rebounds_assists: margin 0.0, hit rate 1.0000, ROI 0.9091, picks 30, dates 3, corr 0.0000.

Real-database numbers are not in this run.
