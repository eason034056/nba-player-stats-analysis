# SPO-167 — Injury backfill accepts 2020-21 and falls back to the latest posted PDF

## Architect sketch

The gate is one constant, `EARLIEST_SEASON_START_YEAR` in `injury_report_slots.py`. `parse_season_start_year` is the only check. The backfill CLI and the fetch CLI both call it. Default seasons stay `(2024, 2025)`.

The exact file for a decision time T is still `report_slot(T)`. That function is unchanged, so the live slot and the scheduler keep asking for one name. The fallback is a second step, used only when that exact file is a recorded 403.

```text
FALLBACK_WINDOW = 24 hours

candidate_slots(moment, *, window=FALLBACK_WINDOW) -> tuple[SlotKey, ...]
    # exact slot first, then earlier slots, newest first
    # every instant is <= moment and >= moment - window
    # hour files step by the previous hour file; minute files step 15 minutes
    # a file after moment is not in the list

choose_posted_report(moment, known, *, window=FALLBACK_WINDOW) -> PostedChoice
    # pure. known maps a URL to "stored" or "missing".
    # use: chosen file, report_at = chosen.instant (<= moment)
    # probe: next unknown URL, newest first
    # miss: every candidate in the window is missing

resolve_posted_report(moment, known, fetch, *, window=FALLBACK_WINDOW) -> PostedChoice
    # thin loop. fetch(url) -> "stored" | "missing" | None
    # None stops the walk (pause). The choice stays "probe", so the date is not done.
    # known is updated in place. A URL already in known is not fetched.
```

`PostedChoice` fields: `kind` (`use` | `probe` | `miss`), `exact`, `chosen`, `report_at`, `probe`.

Where it plugs in: `run_injury_season`, after the one `fetch_urls` call that still loads the exact T slots. Stored exact files are not walked. A missing exact file is handed to `resolve_posted_report`. The fetch closure calls `fetch_urls` for one URL and shares the season's `RateLimiter`, so the 1 second floor still applies and a stored PDF or a recorded 403 is not requested again. The 403 sidecar for the exact URL stays. The row's `report_at` is the time the parser reads from the PDF title (then the filename). No new column.

`_settled` counts a slot as resolved when the exact file is stored, or the exact 403 is recorded and the walk finished (`use` with a stored fallback, or `miss`). A walk that stopped early is not resolved, so the date is not marked done.

The window is 24 hours before T. That reaches the previous evening's last file and stops there. Same Eastern date is walked first because those slots are newer.

## Summary

The injury backfill accepts 2020-21. When the exact file for T (tip minus 3 hours) is missing, it uses the newest PDF already posted at or before T, looking back at most 24 hours. A file after T is never used. The exact 403 is still recorded. A second run writes no new rows and does not download a stored file or a recorded 403 again.

`INJURY_PDF_FETCH_ENABLED` stays false. The scheduler and `fetch_current_slot` still ask for the one exact name.

## Changes

| Area | Files | Change |
|---|---|---|
| Gate | `backend/app/services/injury_report_slots.py` | `EARLIEST_SEASON_START_YEAR` is 2020. Messages use that constant. |
| Resolver | `backend/app/services/injury_report_slots.py` | `candidate_slots`, `choose_posted_report`, `PostedChoice`. Pure. |
| Walk | `backend/app/backfill/injury_reports.py` | `resolve_posted_report` after the exact-slot fetch. Completeness treats a finished fallback as resolved. |
| Gap | `backend/app/services/injury_report_fetcher.py` | Optional shared `RateLimiter` so one-URL probes keep the 1 second floor. |
| CLI text | `backend/scripts/fetch_injury_reports.py`, `backend/app/services/injury_report_games.py` | Say 2020-21 is the earliest season. |
| Tests | `backend/tests/test_spo167_injury_report_fallback.py`, `test_spo149_injury_report_pdfs.py`, `test_spo160_injury_report_backfill.py` | Gate, fallback, 2020-21, opening night, rerun. |
| Docs | this file | Sketch, checks, mutations. |

No migration. `nba_injury_report_rows.report_at` already stores the report time from the PDF title. No default that fetches was changed.

The older `python -m backend.scripts.fetch_injury_reports backfill` now accepts 2020-21, and it still requests only the exact slot. The walk lives in `python -m app.backfill --data injury_reports`.

## Why

- One constant. Every refusal goes through `parse_season_start_year`. Changing the year in a second `if` would drift.
- The exact slot stays `report_slot`. The live path does not walk backward. Fallback runs only after a recorded 403 on a backfill.
- 24 hours is enough to reach the previous evening (the 2020-21 8:30 PM file, and the morning gaps on 2023-10-24) and it stops a missing file from scanning a whole season.
- Newest first, and only candidates whose instant is `<= T`, so a later file cannot win.
- The 403 sidecar stays, so completeness is still "stored PDF or recorded 403", plus "the walk finished". A pause in the middle does not mark the date done.
- The shared limiter is the same 1 second rule the fetcher already owns. A cache hit does not sleep and does not count as a request.

## Tests / Verification

Throwaway PostgreSQL 16 on `127.0.0.1:5441`, database `test`. Not port 5434. Not the production host. `DATABASE_URL` was set to that throwaway server for every pytest command. Docker was not installed on this machine, so Postgres 16 was installed from apt and bound to port 5441. No live CDN fetch. PDFs in the new tests are reportlab drawings. CDN 403 responses are the existing recorded fixtures. No real PDF, PDF text, or player name was added.

- New tests: `pytest tests/test_spo167_injury_report_fallback.py` — 16 passed.
- Related: `test_spo149`, `test_spo160`, `test_spo160_qa_review`, `test_spo150`, `test_spo152` — 123 passed.
- Scheduler filter plus `test_spo152_qa_pr141` — 40 passed, 13 deselected.
- Full backend suite: **2300 passed, 17 skipped, 4 xfailed, 0 failed** (195s).

`TestVpcIdConsole` (3) and `TestNamePrefixConsole` (3) skipped because `terraform` is not on PATH. They were not edited. On a machine that has terraform, the ticket says those six fail the same way on clean `origin/dev`.

### Safety fact (ran)

```text
kind miss
chosen None
later_is_candidate False
report_at None
```

`choose_posted_report` was called with every in-window slot marked missing and one stored file three hours after T. It returned a miss. That later URL is not a candidate.

### Mutation checks (each reverted)

| Change | Result |
|---|---|
| (a) Put the file two hours after T into the candidate list | `test_later_file_only_is_a_miss` and `test_backfill_never_fetches_a_file_after_t` failed. Reverted. |
| (b) Skip `_fill_missing_slots` | `test_2020_21_three_a_day_schedule` failed (`found` was 1, not 2). Reverted. |
| (c) Set `EARLIEST_SEASON_START_YEAR` back to 2021 | `test_gate_accepts_2020_21_and_refuses_2019_20` failed with "seasons before 2021-22 are out of scope". Reverted. |

### Workflow steps

1. Architect first. The sketch above was written before the resolver code. The pure function is `choose_posted_report`. The thin loop is `resolve_posted_report`. It plugs in after the exact-slot `fetch_urls` call inside `run_injury_season`.
2. Root cause. The season gate is only `EARLIEST_SEASON_START_YEAR`. Call sites print that constant. No second year check was added.
3. TDD. `test_spo167_injury_report_fallback.py` was written first. Collection failed with `ImportError: cannot import name 'FALLBACK_WINDOW'`. The implementation then made those tests pass.
4. Blast radius. Grep of `EARLIEST_SEASON_START_YEAR` shows the constant and the one comparison in `parse_season_start_year`. `report_slot` is unchanged, so the monitor, the current-slot fetch, and the scheduler still map T to one file. `put_missing` is still the only 403 write. Ingest, monitor, and scheduler tests passed. The fetch flag default is still false. The safety call above returned a miss.
5. Prove it works. Full suite result is above. Mutations were red, then reverted. `git diff --stat` and `git log` are recorded after the commit in the progress note if this file is updated; the handoff also prints them.

## Follow-ups

- `backend/scripts/fetch_injury_reports.py backfill` accepts 2020-21 and still downloads only the exact name. Use `python -m app.backfill --data injury_reports` for the fallback walk.
- After 2025-12-22 the files are every 15 minutes, so one missing slot can probe up to 96 names inside the 24-hour window. 2020-21, 2023-10-24, and 2024-25 are hour files, so the walk is about 24 names at worst.

## Progress notes (for the docs PR)

SPO-167: injury backfill accepts 2020-21. A missing exact file falls back to the newest PDF at or before T, within 24 hours. The exact 403 is still stored. The live fetch flag stays off. No schema change. Full backend suite on throwaway Postgres 16 at 127.0.0.1:5441: 2300 passed, 17 skipped, 4 xfailed, 0 failed.

## QA round (PR 152, after af86b69)

The fallback step subtracted one microsecond from an Eastern instant. On 2026-03-08 at 03:00 EDT that missing minute becomes 07:59:59Z, which is after T (07:00Z). The walk stopped, the 01:45 AM file was never fetched, and the date was marked done as a miss. `candidate_slots` now steps with `cursor.instant.astimezone(UTC) - timedelta(microseconds=1)`, the same UTC walk as `_latest_mark`. A repeated filename (the fall-back hour) does not stop the walk.

Other aware-Eastern additions and subtractions that choose a slot were moved to UTC in `test_spo167_injury_report_fallback.py` and `test_spo167_qa_review.py`. `decision_time` and `_latest_mark` were already UTC. No other production step subtracts a timedelta from an Eastern instant.

A 404, an HTML 403, or a 5xx streak while probing an earlier file pauses that date only. The probe is not stored as missing, the date is not marked done, and the next run tries it again. Later dates in the season are still fetched, and later seasons still run. A pause on the exact-name batch still stops the run, because that is a block on the client, and the existing pause tests require it. Treating those errors as misses would record a file as absent and finish the day, which is the wrong outcome.

If the 97-step cap is exhausted, `choose_posted_report` still returns `miss` for that short list, and `truncated` is true. `_settled` does not mark that date done.

The done marker still starts with the count lines. Each slot then has `exact_at`, `chosen_at`, `report_at`, and `kind`, as UTC instants, not filenames. `_is_done` still means a non-empty readable file. `_read_done` returns an empty slot list for an older marker, and that date stays finished.

A PDF whose title time is after every T that chose it is not ingested. That choice becomes a probe, so the date is not marked done.

QA file `backend/tests/test_spo167_qa_review.py` is included. One assertion now names `Injury-Report_2026-03-08_03_45AM.pdf`. The original `endswith("03_45AM.pdf")` also rejected yesterday's 03:45 file, which is inside the 24-hour window. Full backend suite on the same throwaway server: 2392 passed, 17 skipped, 4 xfailed, 0 failed.
