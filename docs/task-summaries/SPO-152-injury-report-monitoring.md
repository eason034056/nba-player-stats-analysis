# SPO-152 — Injury-report monitoring

- **Ticket:** SPO-152
- **Branch:** `feature/SPO-152-injury-report-monitoring`
- **Base:** `dev`
- **Repo:** public

## Architect sketch

Written before the monitor. The names below are the ones the code uses.

### What already exists

- Source name: `OFFICIAL_SOURCE = "injuries_nba_official"` in `injury_report_ingest.py`. The BALLDONTLIE list stays `"injuries"`.
- T is tip-off minus 3 hours. `decision_time(tip)` and `game_as_of` are the same subtraction. The file already posted at T is `report_slot(T)`.
- `source_refreshes.error` is text. `complete` false requires an error. A later failure keeps an earlier complete row complete and still stores the error (SPO-157). No new column and no migration: a routine rate must not replace that failure text, and a clean ingest must still store `error` NULL so the SPO-150 and SPO-157 tests stay true.
- The fetcher waits `MIN_GAP_SECONDS` (1.0). Retryable 429, 5xx, and timeouts double that wait, cap at 60 seconds, and pause after 5 in a row. An HTML 403, or a 403 on a URL that was already stored, pauses immediately. An XML 403 is "not posted yet", not a pause. Cache hits are not requests.

### Status record

`record_official_refresh_error(conn, *, refreshed_at, error, league="nba") -> None`

One `source_refreshes` write for this source. `complete` is false on the first write. `rows_seen` and `rows_written` are 0. The conflict rule is the existing `_INSERT_REFRESH`, so a later call does not flip an earlier complete row to false. Parse failures go through this function. Fetch failures go through it too.

Fetch failures are stamped with the job clock (`moment`), not the PDF title minute. A later successful parse does not erase the failure row.

`fetch_failure_text(report) -> str | None`

- `Failed` timeout, or no status: `fetch timeout`
- `Failed` HTTP: `fetch http <status>`
- `Blocked`: `fetch blocked: <reason>`
- paused with none of those: `fetch paused`
- a clean run, including tag `missing`: `None`

The text has no URL and no player name.

### Alert checks

Logger: `app.services.injury_report_monitor`.

| Check | When | Level |
|---|---|---|
| Game-day fetch failed | `fetch_failure_text` is set, or the fetch raised | ERROR |
| T-time report missing | `now` in `[T, tip)` and no complete row at that slot's instant | ERROR |
| NOT YET SUBMITTED rate high, close to tip | rate `>= NYS_RATE_ALERT_THRESHOLD` and `close_to_tip` | WARNING |

`alert_missing_t_time_report(*, now, tip, present) -> None` logs one line, `injury report missing at T`, and nothing else. It logs only while `now` is in `[T, tip)`. Before T and at tip it returns. `alert_missing_slots(conn, *, now, tips)` dedupes by slot instant and does not call the CDN.

`alert_high_nys_rate(*, now, tip, rate) -> None` logs `injury report not_yet_submitted rate 0.XX is high close to tip`.

`note_nys_rate(conn, *, report_at, now, tips) -> float | None`

Rate is NOT YET SUBMITTED rows divided by all rows at `report_at`. Zero rows returns None. The text `not_yet_submitted_rate=0.XX` is written only onto a complete row whose `error` is NULL or already that prefix. A real failure string stays.

### Backoff state

`PauseState(consecutive: int = 0, last_wait: float = 0.0)`

`next_pause(state, report) -> (PauseState, float)`

`pause_after_failure(clock, state, report) -> PauseState`

A failure waits `min_gap * 2^(n-1)`, at least 1 second, at most 60 seconds, and never shorter than `last_wait`. The clock sleeps that long. A clean run returns a zero state and does not sleep. The failure branch records the error, logs, sleeps, and returns. It does not load the slate and it does not request another URL.

Inside one `fetch_urls` call the SPO-149 doubling is unchanged.

### Last success

`last_successful_official_refresh(conn) -> datetime | None`

`SELECT max(refreshed_at) FROM source_refreshes WHERE league = $1 AND source = $2 AND complete`

Incomplete rows are ignored. A complete row that later gained an error still counts: the rows were stored.

`read_last_successful_official_refresh()` uses the process pool. No pool returns None. It does not open a pool and it does not log a URL.

The operator surface is the existing `GET /api/scheduler-status` field `injury_report_last_success` (UTC `YYYY-MM-DDTHH:MM:SSZ`, or null). `GET /api/health` stays `ok`, `service`, `time`. That route is the liveness probe. A database read must not be able to fail it, and the frontend schema names those three fields.

### Unmatched-name stub

`unmatched_name_rate_alert(*, match_method_populated: bool) -> None`

Returns None and does not log. The scheduler does not call it. `ingest_fetch_results` still calls `ingest_report(conn, item, dry_run=False)` with no catalog.

## Thresholds and why

`NYS_RATE_ALERT_THRESHOLD = 0.5`

The rate is NOT YET SUBMITTED rows over every row on that report. Half the lines still unpublished means the file is not coverage. One club on a full slate stays under it. The SPO-150 layout B fixture is 1 of 4 rows (0.25), so that file does not alert.

`CLOSE_TO_TIP = timedelta(hours=3)`

The window is `[tip - 3 hours, tip)`. The start is T, the same instant as `decision_time` and `game_as_of`. Before T, unpublished clubs are normal. From T until tip, a rate at or above 0.50 logs WARNING. At tip the window closes.

Fetch and missing-T alerts are ERROR. The high-rate alert is WARNING because the file arrived; the coverage inside it is thin.

## Rules

1. Fetch HTTP errors, CDN blocks, and timeouts are written to `source_refreshes.error` for `injuries_nba_official`. The job clock is `refreshed_at`. `complete` is false unless a complete row is already there, in which case the SPO-157 rule keeps `complete` true.
2. Parse failures use the same write. The first failure is `complete` false. A later failure keeps an earlier complete row complete.
3. The monitor writes `not_yet_submitted_rate=0.XX` on a complete row only when `error` is NULL or already a rate line.
4. A game-day fetch failure logs ERROR. A missing report at T logs ERROR. A high NOT YET SUBMITTED rate inside the 3-hour window logs WARNING.
5. Last success is the newest `complete` row. Failed rows do not move it.
6. After a paused fetch, the next wait is at least 1 second, doubles, never shrinks, and caps at 60 seconds. A clean fetch resets it. The in-run 1 second gap is unchanged.
7. The failure branch does not walk other slots and does not start another HTTP call.
8. `INJURY_PDF_FETCH_ENABLED` stays false. The job is not registered, and the handler returns before a fetch, when the flag is off.
9. No player catalog is passed to `ingest_report`. Matching is not called from the scheduler.
10. Logs carry counts, rates, slot timestamps, and exception type names. They do not carry player names or request URLs.

## What is stubbed

`unmatched_name_rate_alert` is a no-op. It returns None when `match_method` is not populated, and it also returns None when the flag is true, because this PR does not compute an unmatched rate. It is finished after #133 (the SPO-151 follow-up) merges and a player catalog is wired on purpose. This branch does not pass a catalog and does not call the matcher from the scheduler.

## Mutation results

Recorded after the suite was green. The tree was restored after each check.

1. The body of `record_official_refresh_error` was changed to return without writing. `test_failed_fetch_is_on_the_refresh_row` failed: the refresh query returned `[]` instead of the three error strings. `test_failed_parse_is_on_the_refresh_row` failed: the refresh row was missing (`NoneType`). Restored.
2. `next_pause` was changed to return a zero wait. `test_cdn_block_and_repeated_errors_increase_the_wait` failed: `assert [] == [1.0, 2.0]`. Restored.

## Blast radius

- The fetcher's 1 second gap, cache skip, and in-run backoff are unchanged. `test_spo149_injury_report_pdfs.py` passed. A new test still expects two successful requests to sleep 1.0 second, and a 429 streak to sleep 1, 2, 4, then 8 seconds before it pauses.
- Parse failures still use `_INSERT_REFRESH`. A later failure keeps `complete` true. The SPO-150, SPO-151, and SPO-157 ingest tests passed, including the empty-parse guard.
- The scheduler still registers the fetch job only when `INJURY_PDF_FETCH_ENABLED` is true. The handler still returns before any fetch when the flag is off. Compose, `env.example`, and the settings default were not edited.
- `GET /api/health` is still `ok`, `service`, and `time`. The frontend health schema was not edited. The new timestamp is on `GET /api/scheduler-status`, which had no frontend caller.
- No migration. The runner still ends at `007`. Migration tests passed.
- Docker and CI files were not edited. This machine has no Docker, so the suite was not run with `REQUIRE_DOCKER_TESTS`.

## Simulated run

Fake transport. First response is HTTP 403 with an HTML body. Second response is a PDF drawn in memory.

Log lines:

- `injury pdf fetch paused (403 body was html)` at WARNING
- `injury report fetch failed on a game day (fetch blocked: 403 body was html)` at ERROR

Refresh rows, no player names:

- Block: `complete=false`, `rows_seen=0`, `rows_written=0`, `error=fetch blocked: 403 body was html`. The fake clock slept 1.0 second.
- Recovery: `complete=true`, `rows_seen=1`, `rows_written=1`, `error=not_yet_submitted_rate=0.00`.

The block row is still there after the recovery. The last successful refresh is the recovery row.

## Tests

Throwaway PostgreSQL 16 on port 5441. `DATABASE_URL` set explicitly. No test points at port 5434.

Acceptance coverage is `backend/tests/test_spo152_injury_report_monitoring.py` (13 passed).

Full backend suite: 2089 passed, 17 skipped, 4 xfailed, 0 failed.

The injury, migration, and health files run on their own: 175 passed.

## QA round 1

CDN responses in the acceptance tests load from `backend/tests/fixtures/nba_injury_cdn` through `_cdn()`. HTML 403 uses `html_403.meta.json`. A 429 uses `text_plain.meta.json` with the status passed in. A 200 uses `existing.meta.json` and `synthetic_body.bin`. No fixture file was added or edited. The drawn PDF helper stays. The stand-in CDN body does not parse, so the recovery row is that drawn PDF written after the 200.

The rate text still lives in `source_refreshes.error`. A comment next to `_NYS_RATE_PREFIX` says no reader uses `error` today (readers use `complete`), and that a later reader of `error` would treat the rate as a failure. The rate should get its own column at the next migration.

The missing-T ERROR is limited to `[T, tip)`. At tip and after, that game is quiet. `test_missing_t_error_is_only_inside_the_window` pins it.

QA's 14 tests are in `backend/tests/test_spo152_qa_pr141.py`, applied as written. None of them needed a product-code change beyond the window bound. The fetcher, migrations, settings, and `GET /api/health` were not edited.

Mutation checks, restored before the full suite:

1. One hand-typed HTML 403 was put back in place of `_cdn("html_403.meta.json")`. `test_cdn_responses_come_from_fixtures` failed on `headers={`. Restored.
2. The `[T, tip)` bound was removed. `test_missing_t_error_is_only_inside_the_window` failed (`assert 1 == 0` at tip). Restored.

The two test files together: 29 passed. Full backend suite after the restore: 2105 passed, 17 skipped, 4 xfailed, 0 failed.
