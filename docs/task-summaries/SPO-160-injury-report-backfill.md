# SPO-160 — Backfill official injury reports at decision time

## Architect sketch

T is tip-off minus 3 hours (`decision_time`). The file for T comes from `report_slot`. Several games that share a tip share one file. `slots_for_tips` keeps one slot per URL.

The backfill does not scan every 15-minute file. It asks `games` for one season, groups those tips by `games.date`, and fetches only that date's T slots. One `fetch_urls` call per season, with `recheck_missing=False`, so the fetcher keeps the 1 second gap, the cache, and the 403-is-missing rule. The backfill does not pass a player catalog to `ingest_report`. Match rate is the words `not wired`.

```text
GameTip(bdl_game_id, season, game_date, tip)
DatePlan(game_date, games, slots)          # slots = slots_for_tips(that date)
SeasonCoverage(games, distinct_slots, found, missing, failed,
               rows_parsed, not_yet_submitted, rows_written,
               match_rate, missing_dates, requests_made, paused)

injury_season_list(flags, positional, restart) -> list[int]
    # default (2024, 2025); each token is 2024 or 2024-25

plan_dates(games) -> tuple[DatePlan, ...]

run_injury_season(conn, *, season, store, clock, client,
                  dry_run, no_fetch, restart, fetch=False) -> SeasonCoverage

run_injury_backfill(conn, *, seasons, ...) -> list[SeasonCoverage]
    # sleeps MIN_GAP_SECONDS before the next season when the previous
    # season made an HTTP call. A pause does not start the next season.

format_coverage(report) -> str             # counts only, no player names
```

A finished game date is a file `INJURY_PDF_DIR/_checkpoints/injury_reports/<season>/<YYYY-MM-DD>.done`. The checkpoint table's `data_type` check does not allow a new value, and widening it would be a schema change. The cache directory is already gitignored. `--restart-season` deletes that season's marker files only. It does not delete cached PDFs, so a cached PDF hides a later upstream change to that report even after a restart. Delete the PDF and its sidecar to read the new body. A date is marked done only when every T slot is a stored PDF or a recorded 403, and only when this is not a dry run. The marker is written to a temp file in the same directory and published with `os.replace`. The payload is non-empty counts (season, date, games, found, missing, failed) and has no player name. A marker that cannot be read does not count as done. A zero-byte file still does: the QA check that plants an empty marker expects that date to be skipped, and that check was not one of the two to flip. The writer never publishes an empty file. A pause does not mark the date that stopped, and it does not mark later dates. It also does not start the next season.

The markers live in the PDF cache. Copying a cache that already contains markers onto an empty database skips those dates. Use `--restart-season` or a clean cache for a new database.

`--dry-run` alone reads the cache, like `--no-fetch`. It makes no HTTP request and writes no injury rows, no `source_refreshes` row, no marker, and no new PDF. `--dry-run --fetch` downloads missing T files at one request per second and still writes none of those. `--fetch` without `--dry-run`, and `--fetch` with `--no-fetch`, are argparse errors. `--no-fetch` on a real run is still cache only.

The command stays `python -m app.backfill --data injury_reports` because that command already reads the DSN from an environment variable and masks it. A second script would copy that.

```text
python -m app.backfill --data injury_reports --season 2024 2025 --dsn-env DATABASE_URL
python -m app.backfill --data injury_reports --dry-run --dsn-env DATABASE_URL
python -m app.backfill --data injury_reports --dry-run --fetch --dsn-env DATABASE_URL
python -m app.backfill --data injury_reports --restart-season 2024 --dsn-env DATABASE_URL
```

No season flag means 2024-25 and 2025-26. `INJURY_PDF_FETCH_ENABLED` and the scheduler are not part of this command.

## Summary

The backfill reads tip times from `games` and downloads only the official PDF for T (tip minus 3 hours). It parses and writes through `ingest_report`, with no player catalog. A second run of the same files writes 0 rows. A stopped run leaves a done file per finished game date and does not hand those dates to `fetch_urls` again.

There is no new HTTP route. No official PDF, parsed real row, or missing-date list from a live run is in git. Tests use reportlab PDFs and a fake transport.

## Changes

| Area | Files | Change |
|---|---|---|
| Backfill | `backend/app/backfill/injury_reports.py` | Plan, fetch, ingest, coverage, done-date files |
| CLI | `backend/app/backfill/cli.py`, `__init__.py` | `--data injury_reports`, `--season`, `--no-fetch`, `--fetch`, `--pdf-dir` |
| Ignore | `.gitignore` | Note that done-date files live inside `nba-injury-pdf/` |
| Tests | `backend/tests/test_spo160_injury_report_backfill.py` | Acceptance tests, synthetic PDFs, fake transport |
| Docs | this file | Sketch, runbook, mutations |

The fetcher, the scheduler, settings, and migrations 002/006/007 are unchanged.

## Why

- **Only T.** The plan's history window is one file per game, about 650 to 820 files a season, not every 15-minute name. `plan_dates` calls `slots_for_tips` and nothing else.
- **One fetch call per season.** `fetch_urls` owns the 1 second gap inside that call. Before the next season, if the previous season made an HTTP call, the run sleeps `MIN_GAP_SECONDS` on the same clock. The sleep is never shorter than that.
- **The existing upsert is enough.** `nba_injury_report_rows` updates only when a column `IS DISTINCT FROM` the new value. An identical file makes `RETURNING` empty, so `rows_written` is 0. A new `ON CONFLICT DO NOTHING` is not added. It would also skip a real status correction, which the replace path from SPO-157 still needs.
- **Done dates are files, not a new `data_type`.** `bdl_backfill_checkpoints.data_type` is a check list that does not include `injury_reports`. Widening it is a schema change and would move the migration head past 007, which the existing migration tests pin. The brief allows the PDF store. The marker is `_checkpoints/injury_reports/<season>/<date>.done` under `INJURY_PDF_DIR`, which is gitignored. `--restart-season` deletes that season's markers. Cached PDFs and recorded 403s are still not downloaded again.
- **A block stops the run.** If `fetch_urls` returns `paused`, the run prints the reason and does not start later dates or the next season. It does not call `fetch_urls` again. A 429 streak waits 1, 2, 4, 8 seconds inside the fetcher, then stops. An already stored PDF is not requested in backfill mode, so the fetcher's "stored file returned 403" path is unchanged and is not re-opened here.
- **Match rate is not wired.** `ingest_report` is called without `catalog`. The printed rate is the words `not wired`.

## Runbook

Throwaway Postgres 16 only, on `127.0.0.1:5441`. This PR does not approve Eason's local `nba_history` database or production. Those wait for his explicit OK.

From `backend`, with `DATABASE_URL` set to the database he has approved:

```text
python -m app.backfill --data injury_reports --dry-run --dsn-env DATABASE_URL
```

That reads tips and prints counts from files already cached. It does not call the CDN and it does not write rows, refresh rows, markers, or new PDFs.

```text
python -m app.backfill --data injury_reports --dry-run --fetch --dsn-env DATABASE_URL
```

That is the coverage estimate that talks to the CDN. It reads tips, fetches uncached T files at one request per second, parses, writes no rows, and prints the counts. It does write PDFs under `INJURY_PDF_DIR` (default `/workspace/nba-injury-pdf`). Add `--season 2024-25` to walk one season. Add `--restart-season 2024` to clear that season's done files and walk the dates again; cached PDFs are still not downloaded, so a restart does not reveal an upstream edit of a file that is already cached. Copying a cache that includes `.done` markers onto an empty database skips those dates; use `--restart-season` or a clean cache for a new database.

Expected size, from the research plan: about 650 to 820 requests per season when the cache is empty. At one request per second that is about 11 to 14 minutes of waiting per season, longer only when a download itself takes more than one second (the next wait does not stack on top of a download that already lasted that long). Two default seasons are about 22 to 28 minutes the first time. A second run is 0 requests and 0 new rows.

No request to NBA.com or BALLDONTLIE was made from this machine.

## Tests / Verification

Throwaway PostgreSQL 16 on `127.0.0.1:5441`, database `test`. Not port 5434.

- **This ticket:** `pytest tests/test_spo160_injury_report_backfill.py` — 15 passed.
- **Full backend suite:** `pytest -q` — **2091 passed, 17 skipped, 4 xfailed, 0 failed** (101s). `test_spo132b_optional_vpc.py::TestVpcIdConsole` did not fail.
- Docker is not available here, and `REQUIRE_DOCKER_TESTS` was not set, so the docker migrate-verify test skipped. CI sets that flag and has Docker.
- `git ls-files` has no PDF. The PDF store used by the tests is a temp directory.

### Synthetic CLI, twice

Same throwaway server, one synthetic game, fake transport. First run then second run:

```text
2024-25 games=1 slots=1 found=1 missing=0 failed=0 not_attempted=0 rows_parsed=2 not_yet_submitted=1 rows_written=2 match_rate=not wired requests=1
2024-25 missing_dates=none
2024-11-14 games=1 slots=1 found=1 missing=0 failed=0 not_attempted=0 rows_parsed=2 not_yet_submitted=1

2024-25 games=1 slots=1 found=1 missing=0 failed=0 not_attempted=0 rows_parsed=2 not_yet_submitted=1 rows_written=0 match_rate=not wired requests=0
2024-25 missing_dates=none
2024-11-14 games=1 slots=1 found=1 missing=0 failed=0 not_attempted=0 rows_parsed=2 not_yet_submitted=1
```

The player name used in the synthetic PDF is not in either report.

### Mutation checks

Each edit was restored. `tests/test_spo160_injury_report_backfill.py` then passed again (15), and the full suite above is the restored code.

1. **Fetch every 15-minute slot instead of only T.** `plan_dates` walked six hours of quarter hours. `test_only_decision_time_urls_are_requested` failed: `assert set(transport.urls) == expected`, with extra files such as `Injury-Report_2024-11-15_04PM.pdf` and `Injury-Report_2024-11-16_04PM.pdf`.
2. **Make dry-run write.** `ingest_report` was called with `dry_run=False`. `test_dry_run_writes_zero_rows_and_prints_coverage` failed: row counts were `(2, 2)` instead of `(0, 0)` (injury rows and `source_refreshes`).
3. **Drop the resume skip.** Every date was sent to `fetch_urls` again. `test_resume_skips_done_dates` failed because `Injury-Report_2024-11-14_03PM.pdf` was handed over after that date was done.

## Blast radius

| Surface | Result |
|---|---|
| Games and stats backfill | Unchanged path. Covered by the full suite, including `test_backfill_cli.py`. |
| Opening backfill and its checkpoints | Unchanged. `injury_reports` does not insert into `bdl_backfill_checkpoints`. |
| Ingest rules from 150, 151, 157 | `ingest_report` SQL is untouched. No catalog is passed. Those test modules passed. |
| Fetcher live path and scheduler | `injury_report_fetcher.py` and `scheduler.py` are not edited. The flag still defaults to false. The backfill is not registered as a job. |
| Migrations | No new SQL file. Head stays 007. |
| Docker / CI | No workflow edit. Local docker verify skipped, as above. |
| `.gitignore` | `nba-injury-pdf/` still ignored. Done files live under that directory. |
| Public route | None. |

## pstack A–F

- **A. Understand.** Read the fetcher, slots, games, and ingest modules, `app/backfill`, migrations 002/006/007, and the SPO-149/150/151/157 tests. T is tip minus 3 hours. The URL is the CDN base plus `Injury-Report_YYYY-MM-DD_` and either `HHAM`/`HHPM` (the HH:30 file) or `HH_MMAM`/`HH_MMPM` after 2025-12-22 09:00 ET. Backfill does not re-request a stored PDF or a recorded 403. A 429 or 5xx streak of 5, or an HTML 403, sets `RunReport.paused`. The checkpoint table's primary key is `(league, data_type, season, shard_key)` and its `data_type` check has no injury value.
- **B. Architect.** The sketch at the top of this file was written before the implementation.
- **C. Tests first.** The new test module was collected before `injury_reports.py` existed. Collection failed with `ModuleNotFoundError: No module named 'app.backfill.injury_reports'`.
- **D. Fix root causes.** After the first green library tests, the CLI still fell through into the opening backfill and raised `ValueError: unknown backfill data 'injury_reports'`. That branch is now `elif`, so an injury run does not call the opening walker. Tests were not weakened.
- **E. Blast radius.** The table above. Full suite: 2091 passed, 17 skipped, 4 xfailed, 0 failed.
- **F. Prove it.** The same full suite on the throwaway server, the two coverage reports above, and the three mutations. Each mutation was restored before the full suite.

## QA round 1

Review at `00b652b`. One new commit on the same branch. The fetcher, scheduler, settings, and migrations are still untouched.

- **M1.** CDN statuses, header maps, and bodies in `test_spo160_injury_report_backfill.py` load through `_cdn(meta_name, status=None)` from `tests/fixtures/nba_injury_cdn`. Reportlab PDFs stay. `test_cdn_responses_come_from_fixtures` fails if a 403 body or a header map is typed in that module. Nothing under `nba_injury_cdn` was edited. The QA patch's own fixtures under `tests/fixtures/spo160_qa` are unchanged.
- **SF1.** `--dry-run` alone makes zero HTTP requests and writes no rows, no `source_refreshes`, no `.done` file, and no new PDF. It reports from the cache, the same as `--no-fetch`. `--dry-run --fetch` downloads missing T files at one request per second and still writes none of those. `--fetch` without `--dry-run`, and `--fetch` together with `--no-fetch`, exit non-zero from argparse. `--no-fetch` on a real run is still cache only.
- **SF2.** `_mark_done` writes a sibling temp file, then `os.replace`. The payload is non-empty counts and has no player name. A marker that cannot be read does not count as done. A zero-byte file still does. `test_empty_done_file_is_treated_as_finished` is one of the 14 checks that were not flipped, and it plants an empty marker and expects that date to be skipped. Treating empty as not done made that check fail, so the code keeps the pinned behavior. The writer still never publishes an empty file.
- **SF3.** The module docstring and this file say that a cached PDF hides a later upstream change even after `--restart-season` (restart clears markers only), and that copying a cache that already has markers onto an empty database skips those dates.
- **Pause.** A pause in season 1 does not start season 2, so season 2 makes no requests. `test_pause_in_the_first_season_makes_no_requests_in_the_second` covers that, and the QA file covers the same stop for 429, 500, and an HTML 403.

### Counts

Throwaway PostgreSQL 16 on `127.0.0.1:5441`. Not port 5434.

- `pytest tests/test_spo160_injury_report_backfill.py tests/test_spo160_qa_review.py` — 38 passed (22 in the original module, 16 in the QA module).
- Full backend suite: `pytest -q` — **2114 passed, 17 skipped, 4 xfailed, 0 failed**.
- `ruff check` with the CI selection `E9,F63,F7,F82` on the edited Python files — all checks passed.

### Mutations

Each edit was restored before the full suite.

1. **Hand-typed 403 put back.** `test_cdn_responses_come_from_fixtures` failed: `AssertionError: XML_403`.
2. **Dry-run fetches again.** `_cache_only` ignored `--dry-run`. `test_dry_run_writes_zero_rows_and_prints_coverage` failed (`assert 3 == 0`) and `test_dry_run_makes_no_requests_and_writes_no_rows_refreshes_or_markers` failed because the transport saw the T URL.
3. **Non-atomic empty marker.** `_mark_done` used `write_text("")` and did not call `os.replace`. `test_done_marker_write_is_temp_then_rename` failed, and `test_done_marker_payload_is_non_empty_and_has_no_player_name` failed on an empty payload.
4. **No stop after a pause.** The next season started. `test_pause_in_the_first_season_makes_no_requests_in_the_second` failed (`assert 2 == 1`), and `test_html_403_pauses_on_the_first_response` failed the same way.

### Blast radius

`injury_report_fetcher.py`, `scheduler.py`, settings, and the migrations are not in the diff. Games, stats, and opening backfill tests are in the full suite above and passed.
