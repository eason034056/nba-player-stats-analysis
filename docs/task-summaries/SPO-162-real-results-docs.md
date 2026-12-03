# SPO-162 — Record the real-data retrain results

- **Ticket:** SPO-162 real-data results docs
- **Branch:** `feature/SPO-162-real-results-docs`
- **Base:** `dev`

## Summary

The real two-season retrain has numbers now. `docs/decisions/SPO-162/results.md` no longer says the real-database section is pending. The run used code `3c3224b` on a private read-only copy of the history database. Train is 39,524 rows on or before 2026-01-15. The scored validation set is 13,183 rows on 80 dates. The real-opener subset, 2026-01-27 through 2026-03-22, is 7,998 rows on 49 dates.

The tool keeps the box-score arm. No wider arm beat the last-10 mean and the box-score arm on every counting market. The placeholder flag stays off. The exclude-exactly-T flag stays off.

A separate check reproduced the report and found no timestamp leak. The both arm's lower error comes from the prop line, which is now an input. At pick level it has no edge. Its hit rate does not clear the 52.4% break-even at −110, its posted-odds return is negative, and its error is worse than or tied with the line. Correlation with the points line is 0.986. No model arm may drive recommendations. That is the SPO-165 gate.

## Changes

| File | What changed |
|---|---|
| `docs/decisions/SPO-162/results.md` | Replaced the pending real-database section with the run facts, the coverage table, the per-arm error tables, the tool verdict, the independent check, and the conclusion. The synthetic fixture section is unchanged. |
| `docs/task-summaries/SPO-162-real-results-docs.md` | This note. |

No code file changed. No parquet, no player row, no player name, and no connection string is in the doc. The database is named only as a private read-only copy of the history database.

## Why

The page still told a reader that real-database metrics were pending after the run and the check were done. Leaving that sentence in place would let a later ticket treat the fixture result, or the MAE drop, as a reason to change recommendations. The written rule and the pick-level check both say not to.

## Tests

Docs only. There is no code guard to break on purpose, so there is no mutation check. The check that applies here is a read of the new section:

- The pending heading is gone.
- The tool verdict is the sentence the command printed.
- The subset table matches the tool lines in the collapsed section.
- The pick table matches the independent check.
- A search of the new text finds no host, no port, no connection string, and no private path.

## Follow-ups

- SPO-165 stays the gate. No model arm drives a recommendation from this run.
- SPO-164 scores the residual against the line by hit rate and by return at posted odds.
- The injury arm stays unmeaningful until official injury rows have player ids.

## Progress notes (for the docs PR)

SPO-162 real-data results are written. Code `3c3224b`, cutoff 2026-01-15, 39,524 training rows, 13,183 scored validation rows on 80 dates, real-opener subset 7,998 rows on 49 dates. Recommendation stays `keep_box_score`. Placeholder and exclude-exactly-T flags stay off. The both arm lowers MAE by tracking the prop line and does not beat the line at pick level. Next measurement is SPO-164, judged by hit rate and posted-odds return. Injury waits on player ids.
