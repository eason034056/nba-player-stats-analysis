# SPO-162 — Results

## Synthetic fixture

The fixture is `backend/tests/fixtures/spo162/`. It is 13 made-up rows. Six training rows are below the leaf size of 20, so the trees do not split. A sum model predicts the training mean. Points labels in train are 10, 10, 30, 30, 10, 30, so the mean is 20. The four scored validation labels are 10, 30, 10, 30, so points MAE is 10 and pinball at 0.5 is 5. The last-10 points value is 10, so the naive points MAE is also 10. The other sum markets are constant, so both MAE values are 0. Double-double training rate is 0.5, so Brier is 0.25. Triple-double training rate is 1/6, so Brier is (1/6) squared.

Command, from `backend/`, with `DATABASE_URL` empty:

```
DATABASE_URL="" python -m app.ml.retrain_two_seasons \
  --dataset tests/fixtures/spo162/strict.json \
  --dataset-placeholder tests/fixtures/spo162/placeholder.json \
  --dataset-exclude-props-at-t tests/fixtures/spo162/exclude.json \
  --cutoff 2026-01-15 \
  --real-opener-window 2026-01-27:2026-03-22 \
  --bootstrap-draws 5000 \
  --seed 162 \
  --out ../docs/decisions/SPO-162/synthetic_metrics.json \
  --report ../docs/decisions/SPO-162/synthetic_report.md
```

The run used scikit-learn 1.9.1. It did not query a database. `code_version` is `dc71665`. Recommendation: `keep_box_score`. The printed sentence says the exactly-T exclusion is not the baseline and that prop arms are not measurable. Train rows 6. Validation rows 5. Shared scored rows 4. Train dates end 2026-01-15. Validation dates start 2026-01-16. Validation game dates: 2, which is below the gate of 8. The default real-opener window keeps 2 of those scored rows, on 1 game date (2026-02-01). Points MAE on that subset is still 10. `synthetic_metrics.json` holds summary stats (counts, MAE, pinball, Brier, calibration bins, and interval endpoints). It does not store bootstrap draws or per-row arrays.

Every sum-market interval against the naive mean and against the box-score arm is 0. A tie is not a win. Triple-double Brier differs from the naive rate by about 1e-17. That is floating-point dust. The rule treats a gap smaller than 1e-9 as a tie.

Strict scored rows: injury share 0.5, game-odds share 0, prop-line share 1 (points only, standing in for `snapshot_at <= T`). The exclude-exact-T file clears those prop columns, so that share is 0 on both seasons. `exact_t_is_load_bearing` is true on this toy file and `tip_admission_worth_a_ticket` is false. Placeholder scored rows: game-odds share 1. The placeholder flag did not change the prop column. Arm (b) is fit as specified and is not tuned. The official injury rows on the real database currently have no player ids.

Full lines are in `synthetic_report.md`. The JSON `code_version` is `dc71665`.

## Real database

These figures are from exports built on a private read-only copy of the history database. The trainer command does not open a database, so its own report still prints "Real-database metrics are PENDING." That line is a label in the tool. The numbers below are the real run. This file has aggregates only. It has no player row, no player name, and no connection string.

### Run

The run used code `3c3224b`, the head of the change merged in #145. The league is NBA only. The exports cover 2023-24 through 2025-26, so the first modeled season has a prior season of form. The fitted training rows are the 39,524 rows dated on or before the cutoff, from 2024-25 and 2025-26.

The cutoff is 2026-01-15. Training dates are on that day or earlier. The first validation date is 2026-01-16. Validation has 13,350 regular-season pregame rows. 13,183 of them have every label and a last-10 value, on 80 game dates. All six arms and the last-10 mean use those same 13,183 rows.

The real-opener subset is game dates 2026-01-27 through 2026-03-22, inclusive. That is 7,998 of the scored rows, on 49 dates. Forty-nine dates is enough for the prop arms to be measurable. The full 80-date validation stays in the report as the secondary score for those arms.

The interval is a paired bootstrap: 5,000 draws, seed 162, one cluster per game date. A negative number means the first arm has lower error. Pinball at 0.5 is half of MAE here, because the models predict a mean.

### Tool verdict

The command printed this, and the flags stay off:

> Keep the box-score arm. No injury, odds, or both arm beat the naive last-10 mean and the box-score arm on every counting market. A tie is not a win. The placeholder arm is not the baseline. The flag stays off. The exactly-T exclusion is not the baseline. That flag stays off. Prop arms use the real-opener subset as the primary evidence. Full-validation results on placeholder-stamped props are secondary.

### Why that verdict

The written rule asks an arm to beat the last-10 mean and the box-score arm on every counting market at once, and not to get worse on double-double or triple-double. Beat means the whole 95% interval is on the better side of zero.

On the real-opener subset, the both arm is better than the last-10 mean on points, rebounds, assists, and the four combined markets. It is not better on threes, steals, or blocks. On blocks it is worse than the last-10 mean. On triple-double its Brier score is worse than the last-10 rate. One miss is enough. The both arm does not become the baseline. The odds arm and the placeholder arm fail the same all-markets test. The exclude-exact-T arm is close to the box-score arm, because it fit no prop-line column (see the check below).

The box-score arm is clearly worse than the last-10 mean on points, threes, and blocks. The rule still keeps it. No wider arm cleared every market.

### Prop-line coverage

Shares are the fraction of regular-season pregame rows with any non-null prop line. Injury share is 1.0 because a count column is filled. On this copy the player-level injury fields are empty, so that share is not evidence of a useful injury feature.

| Export | Season | Rows | Injury | Game odds | Prop line |
|---|---:|---:|---:|---:|---:|
| Strict, line at or before T | 2024-25 | 26,251 | 1.000 | 0.001 | 0.576 |
| Strict, line at or before T | 2025-26 | 26,623 | 1.000 | 0.792 | 0.668 |
| Placeholder openers admitted | 2024-25 | 26,251 | 1.000 | 1.000 | 0.576 |
| Placeholder openers admitted | 2025-26 | 26,623 | 1.000 | 1.000 | 0.668 |
| Exact-T props dropped | 2024-25 | 26,251 | 1.000 | 0.001 | 0.000 |
| Exact-T props dropped | 2025-26 | 26,623 | 1.000 | 0.792 | 0.226 |

The 2025-26 prop share is 0.668 with stamps at or before T, and 0.226 after stamps exactly at T are dropped. `exact_t_is_load_bearing` is false, because 0.226 is not below 0.20. A tip-admission ticket is false. Admitting tip-stamped game odds fills the game-odds share to 1.0 and does not change the prop share.

| Rows | Inside 2026-01-27..03-22 | Outside that window |
|---|---:|---:|
| All regular-season pregame | 0.742 (8,101 rows) | 0.378 (71,140 rows) |
| 2025-26 regular-season pregame | 0.742 (8,101 rows) | 0.636 (18,522 rows) |

The 8,101 window rows include 203 that the shared mask does not score. The scored subset is 7,998.

### Error on the real-opener subset

This is the primary table for the prop arms. MAE is in stat units. The interval is both minus the last-10 mean.

| Market | Last-10 | Box | Injury | Odds | Both | Both minus last-10 |
|---|---:|---:|---:|---:|---:|---|
| Points | 4.661 | 4.696 | 4.640 | 4.484 | 4.463 | −0.199 [−0.247, −0.153] |
| Rebounds | 1.941 | 1.950 | 1.929 | 1.888 | 1.876 | −0.065 [−0.085, −0.046] |
| Assists | 1.380 | 1.381 | 1.380 | 1.339 | 1.345 | −0.035 [−0.047, −0.023] |
| Threes | 0.904 | 0.922 | 0.918 | 0.915 | 0.910 | +0.006 [−0.001, +0.013] |
| Steals | 0.742 | 0.739 | 0.738 | 0.739 | 0.740 | −0.002 [−0.010, +0.006] |
| Blocks | 0.518 | 0.546 | 0.542 | 0.542 | 0.542 | +0.024 [+0.020, +0.027] |
| Points + rebounds | 5.644 | 5.647 | 5.587 | 5.403 | 5.352 | −0.292 [−0.341, −0.242] |
| Points + assists | 5.177 | 5.187 | 5.139 | 4.947 | 4.916 | −0.261 [−0.312, −0.211] |
| Rebounds + assists | 2.673 | 2.677 | 2.642 | 2.586 | 2.570 | −0.104 [−0.131, −0.074] |
| Points + rebounds + assists | 6.185 | 6.174 | 6.100 | 5.878 | 5.821 | −0.363 [−0.421, −0.311] |
| Double-double (Brier) | 0.066 | 0.053 | 0.053 | 0.052 | 0.052 | −0.013 [−0.016, −0.011] |
| Triple-double (Brier) | 0.0050 | 0.0051 | 0.0052 | 0.0051 | 0.0061 | +0.0012 [+0.0002, +0.0021] |

The placeholder arm stays within a few hundredths of the both arm. The exclude-exact-T arm stays near the box-score and injury arms.

On the full 80-date validation the order is the same. Points MAE is 4.704 for the last-10 mean, 4.736 for box-score, and 4.523 for both. Both minus last-10 is −0.181 [−0.224, −0.139]. Threes, steals, and blocks still fail the all-markets test, and triple-double Brier for the both arm is still worse than the last-10 rate.

<details>
<summary>Tool lines, real-opener subset (primary)</summary>

Rounded figures above come from these lines. A negative minus-naive or minus-box number is lower error for the first arm.

- Points MAE: last-10 4.661065, box 4.695848, injury 4.639700, odds 4.484328, both 4.462510, placeholder 4.468559, exclude-exact-T 4.634626. Both minus last-10 −0.198555 [−0.246869, −0.152802]. Both minus box −0.233338 [−0.272654, −0.195180].
- Rebounds MAE: last-10 1.940948, box 1.949801, injury 1.929154, odds 1.888357, both 1.875580, placeholder 1.876433, exclude-exact-T 1.927839. Both minus last-10 −0.065368 [−0.084829, −0.046361].
- Assists MAE: last-10 1.379720, box 1.381437, injury 1.380171, odds 1.338545, both 1.344560, placeholder 1.346101, exclude-exact-T 1.372125. Both minus last-10 −0.035159 [−0.046540, −0.023343].
- Threes MAE: last-10 0.904251, box 0.922469, injury 0.917796, odds 0.915076, both 0.909781, placeholder 0.912558, exclude-exact-T 0.919443. Both minus last-10 +0.005530 [−0.001253, +0.012561].
- Steals MAE: last-10 0.742336, box 0.739255, injury 0.737552, odds 0.739228, both 0.739928, placeholder 0.735443, exclude-exact-T 0.740023. Both minus last-10 −0.002407 [−0.010321, +0.005690].
- Blocks MAE: last-10 0.518405, box 0.545967, injury 0.542206, odds 0.541695, both 0.541910, placeholder 0.537312, exclude-exact-T 0.541608. Both minus last-10 +0.023505 [+0.019903, +0.027367].
- Points + rebounds MAE: last-10 5.643998, box 5.647161, injury 5.586953, odds 5.402969, both 5.352448, placeholder 5.355961, exclude-exact-T 5.587767. Both minus last-10 −0.291551 [−0.340676, −0.242424].
- Points + assists MAE: last-10 5.176669, box 5.187026, injury 5.139284, odds 4.946640, both 4.915733, placeholder 4.906821, exclude-exact-T 5.134260. Both minus last-10 −0.260936 [−0.312031, −0.211241].
- Rebounds + assists MAE: last-10 2.673381, box 2.676905, injury 2.642240, odds 2.586170, both 2.569792, placeholder 2.568411, exclude-exact-T 2.634330. Both minus last-10 −0.103589 [−0.131487, −0.073810].
- Points + rebounds + assists MAE: last-10 6.184584, box 6.174126, injury 6.100487, odds 5.878208, both 5.821151, placeholder 5.819040, exclude-exact-T 6.094899. Both minus last-10 −0.363433 [−0.420933, −0.310555].
- Double-double Brier: last-10 0.065767, box 0.053334, injury 0.053246, odds 0.052125, both 0.052418, placeholder 0.051609, exclude-exact-T 0.053699. Both minus last-10 −0.013349 [−0.015517, −0.011314]. Both minus box −0.000916 [−0.002029, +0.000175].
- Triple-double Brier: last-10 0.004976, box 0.005118, injury 0.005199, odds 0.005127, both 0.006137, placeholder 0.004826, exclude-exact-T 0.004792. Both minus last-10 +0.001160 [+0.000234, +0.002100].

</details>

<details>
<summary>Tool lines, full validation (secondary for prop arms)</summary>

- Points MAE: last-10 4.703747, box 4.735937, injury 4.663406, odds 4.558160, both 4.523235, placeholder 4.527638, exclude-exact-T 4.657507. Both minus last-10 −0.180513 [−0.224080, −0.139400]. Both minus box −0.212702 [−0.241024, −0.185021].
- Rebounds MAE: last-10 1.940613, box 1.952695, injury 1.932523, odds 1.899908, both 1.887260, placeholder 1.884720, exclude-exact-T 1.936216. Both minus last-10 −0.053352 [−0.069659, −0.036923].
- Assists MAE: last-10 1.396951, box 1.400269, injury 1.393749, odds 1.363046, both 1.364120, placeholder 1.364672, exclude-exact-T 1.389018. Both minus last-10 −0.032831 [−0.042626, −0.022495].
- Threes MAE: last-10 0.905818, box 0.924600, injury 0.920569, odds 0.916779, both 0.910391, placeholder 0.911258, exclude-exact-T 0.923033. Both minus last-10 +0.004573 [−0.001152, +0.010336].
- Steals MAE: last-10 0.739528, box 0.738350, injury 0.734855, odds 0.735787, both 0.736835, placeholder 0.732142, exclude-exact-T 0.737836. Both minus last-10 −0.002693 [−0.008549, +0.003242].
- Blocks MAE: last-10 0.513161, box 0.540114, injury 0.537677, odds 0.537158, both 0.537720, placeholder 0.534180, exclude-exact-T 0.537193. Both minus last-10 +0.024560 [+0.021078, +0.027857].
- Points + rebounds MAE: last-10 5.691694, box 5.700946, injury 5.621847, odds 5.487039, both 5.412843, placeholder 5.420545, exclude-exact-T 5.625027. Both minus last-10 −0.278851 [−0.328313, −0.233136].
- Points + assists MAE: last-10 5.227831, box 5.230401, injury 5.155151, odds 5.019532, both 4.963471, placeholder 4.956032, exclude-exact-T 5.157776. Both minus last-10 −0.264360 [−0.309878, −0.220607].
- Rebounds + assists MAE: last-10 2.697345, box 2.706215, injury 2.663066, odds 2.622842, both 2.602119, placeholder 2.597573, exclude-exact-T 2.663538. Both minus last-10 −0.095227 [−0.120257, −0.071201].
- Points + rebounds + assists MAE: last-10 6.238186, box 6.233286, injury 6.126303, odds 5.967176, both 5.888632, placeholder 5.879190, exclude-exact-T 6.127997. Both minus last-10 −0.349554 [−0.400918, −0.303207].
- Double-double Brier: last-10 0.066448, box 0.054520, injury 0.054239, odds 0.053356, both 0.053509, placeholder 0.052565, exclude-exact-T 0.054716. Both minus last-10 −0.012939 [−0.014672, −0.011245]. Both minus box −0.001011 [−0.001876, −0.000123].
- Triple-double Brier: last-10 0.005357, box 0.005389, injury 0.005420, odds 0.005476, both 0.006275, placeholder 0.005296, exclude-exact-T 0.005199. Both minus last-10 +0.000918 [+0.000358, +0.001552].

</details>

### Independent check

A separate pass reproduced the run and looked for a timestamp leak. It agrees with the verdict, with the caveats below. It does not read the MAE drop as a betting edge.

The rerun of code `3c3224b` matched. The report was byte-identical. The metrics file differed only in path strings. A separate refit produced the same counts, 7,998 rows and 49 dates, and the same points errors: last-10 4.661, box-score 4.696, both 4.463, both minus last-10 −0.199.

The window edges on the copy match the dates in the command. 2026-01-26 is entirely exactly-T stamps. 2026-01-27 has none. 2026-03-22 is mixed: 31.8% of that day's props are stamped exactly at T. From 2026-03-23 on, at least 99.5% are exactly-T.

No timestamp leak was found:

- Decision time is tip minus 3 hours on every checked row, 85,089 rows, with no fallback to another clock.
- Prop lines rebuilt as the median book line with `snapshot_at` at or before T match the strict export and the placeholder export. The stricter "before T" rule matches the exclude export. No mismatches.
- Letting snapshots through up to tip produces mismatches, so the check can see a leak. 662 rows fall between T and tip and are excluded. None are after tip.
- The prop table used here has only opening rows, one per book. No closing line is a feature.
- Inside the window, the visible lines are early stamps. The median lead is 940 minutes before T, and 0.46% sit exactly at T.
- Every training line is an exactly-T backfill. So are 97.5% of test lines outside the window.
- The exclude export differs from the strict export only on the prop-line columns. The placeholder export differs only on the game-odds columns. The three files have the same row keys.
- Form features rebuilt from games dated before the target game match. A control that allows the same day does not.
- The injury count that has values matches the latest report at or before T. The other injury values on this copy are 0 or missing.
- Opening totals rebuilt at or before T match. A control with no time limit does not.
- The last training date is 2026-01-15 and the first validation date is 2026-01-16. The cutoff day is in the training set, which is the written rule.

One thing was not verifiable. The copy does not show whether a stored opening number is the number that was up at the recorded open time, or a later overwrite. The vendor update time is empty on every row, and the copy has no second source of lines. Comparing line error inside and outside the window does not settle it. Points line MAE is 4.831 inside the window and 4.898 on test dates outside it. Points + rebounds + assists is 6.172 inside and 6.114 outside.

### Picks, not just error

On the real-opener subset, a pick is over when the prediction is above the line and under when it is below. Pushes are skipped. The line is the same median the model saw. Posted return uses the median payout of the books that posted that line. Hit-rate intervals are date-cluster bootstraps, 2,000 draws, seed 162. A positive "both minus line" means the model has higher MAE than the line itself.

| Market | Both picks and hit rate | Box hit | Last-10 hit | Both return at posted odds | Line MAE | Both minus line MAE |
|---|---|---:|---:|---:|---:|---|
| Points | 5,765 / 51.5% [50.3, 52.7] | 50.3% | 50.6% | −3.4% | 4.831 | +0.033 [+0.007, +0.059] |
| Rebounds | 5,514 / 50.3% [48.6, 51.9] | 51.2% | 51.1% | −7.1% | 1.983 | +0.024 [+0.009, +0.039] |
| Assists | 4,808 / 51.8% [50.5, 53.1] | 52.9% | 52.3% | −5.4% | 1.562 | +0.010 [−0.002, +0.021] |
| Points + rebounds | 5,131 / 50.6% | 51.0% | 50.6% | −5.1% | 5.732 | +0.057 [+0.029, +0.084] |
| Points + assists | 4,201 / 50.6% | 50.0% | 50.5% | −5.6% | 5.530 | +0.062 [+0.030, +0.093] |
| Rebounds + assists | 4,077 / 50.2% | 51.8% | 50.5% | −5.7% | 2.821 | +0.048 [+0.028, +0.069] |
| Points + rebounds + assists | 5,209 / 50.3% [49.0, 51.7] | 50.4% | 49.8% | −5.3% | 6.172 | +0.072 [+0.034, +0.111] |

No arm's hit-rate interval clears 52.4% on points, rebounds, assists, or a combined market. 52.4% is the break-even hit rate at −110 odds. Posted-odds return is negative for every arm in every market. The only positive case in the check is always-under on steals, +0.4% with an interval from −2.6% to +3.5%. On threes and steals, hit rates of 53% to 55% at −110 are the under bias, not the model. Always-under hits 55.1% on threes, and at posted odds that is −1.4%.

The both prediction follows the line. Correlation on points is 0.986. The average absolute gap from the line is 0.78 points, against 1.72 for the last-10 mean. The both arm's error is worse than or tied with the line. Assists is a tie: +0.010 [−0.002, +0.021].

No blocks line and no triple-double line are in the data. Double-double lines are milestone prices only, so double-double has no over/under check.

A mix that uses the both arm on points, rebounds, assists, the combined markets, and double-double, and the box-score arm on threes, steals, blocks, and triple-double, beats the last-10 mean and the box-score arm on the seven counting markets. The intervals sit clear of zero on the 49-date subset, the 80-date test, both halves of the window (2026-01-27 through 02-25, 3,958 rows and 24 dates, then 2026-02-26 through 03-22, 4,040 rows and 25 dates), and the test dates outside the window (5,185 rows, 31 dates). On the subset, points + rebounds + assists versus the last-10 mean is −0.364 [−0.423, −0.310]. The same gap is −0.424 in the first half and −0.304 in the second. Points versus the last-10 mean is −0.228 in the first half and −0.170 in the second. That is an error result. It is not a betting result. Double-double beats the last-10 rate in every scope (subset −0.0133 Brier) and does not clearly beat the box-score arm (subset −0.0009 [−0.0020, +0.0001]). Threes and blocks in that mix lose to the last-10 mean (subset +0.018 [+0.012, +0.025] and +0.028 [+0.024, +0.031]). Steals and triple-double are ties.

The kept box-score arm loses to the last-10 mean on points: +0.035 [+0.003, +0.067] on the subset, and +0.032 on the full test. On the full test it also loses on rebounds (+0.012). The rule keeps it because the wider arms do not win every market.

Three other facts from the same check:

- The exclude-exact-T arm is not a leak test. Every training line is stamped exactly at T, so that arm fits zero prop-line columns. Its points gap versus the last-10 mean is about −0.026, against about −0.199 for the both arm. That collapse does not show whether exactly-T stamps matter on the test dates.
- The model is trained on backfilled exactly-T lines and scored on real openers about 15 hours earlier. Whether a backfilled value was the value at the stamp is unknown.
- 72% of subset rows have a points line (5,789 of 7,998). On the rows without one, both versus last-10 on points is a tie, −0.057 [−0.121, +0.009]. Those rows still have game odds and a missing-line signal, which helps against the box-score arm (−0.165). Forty-nine dates and 12 markets were tested with no correction for the number of tests. The points, rebounds, assists, and combined-market gaps are large next to their intervals and show up in both halves. The double-double and steals gaps do not.

### Conclusion

No model arm may drive recommendations. That is the SPO-165 gate. The MAE gain on the counting markets is the prop line sitting in the feature list. At pick level that gain has no edge over the line, and the posted-odds return is negative.

The next measurement is SPO-164: the residual against the line, scored by hit rate and by return at posted odds. The injury arm is not meaningful until official injury rows have player ids.
