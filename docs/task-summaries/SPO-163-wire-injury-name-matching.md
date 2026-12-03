# SPO-163 — Wire injury-report name matching into the backfill

- **Ticket:** SPO-163
- **Branch:** `feature/SPO-163-wire-injury-name-matching`
- **Base:** `dev`
- **Repo:** public

## Summary

New injury-report rows from the backfill, the cache ingest script, and the scheduler ingest path now get `bdl_player_id` and `match_method`. Each of those runs loads the player catalog once and passes that same object into every `ingest_report`. `MATCH_RATE` is the word `wired`.

Six nickname aliases were added. A step with two or more candidates stores `ambiguous` or `ambiguous_g_league` and a null id. A step with nobody stores `unmatched` or `unmatched_g_league`. `match_method` is unconstrained `TEXT`, so there is no new migration. Migration `007` stays the newest on `dev`.

Run from the repository root, the same way as `python -m backend.scripts.ingest_injury_reports`:

`python -m backend.scripts.rematch_injury_reports`

That module path does not import when the working directory is `backend/`. It updates only `bdl_player_id` and `match_method` on `nba_injury_report_rows`. A matched id is upserted into `players` first because of the foreign key. A stored non-null id is kept when this pass would clear it or replace it with a different player, unless the stored method is `unmatched`, `unmatched_g_league`, `ambiguous`, `ambiguous_g_league`, or `exact_other_season`. `exact_other_season` is reopenable only when the new decision is `exact_team_season` or `exact_season`, so a wrong cross-season id can be corrected without being replaced by a fuzzy or initial near-name. `exact_team_season`, `exact_season`, `fuzzy_team`, and `surname_initial` stay closed. The season line includes `kept=N`. `--dry-run` prints per-season counts and writes nothing, including no player upsert. A second run updates nothing. A row whose method is `held` is counted and left alone. This was not run against a real database. A database error while loading the catalog logs the error type and the fetched PDFs are still ingested.

## Changes

| Area | Files | Change |
|---|---|---|
| Backfill | `backend/app/backfill/injury_reports.py` | One catalog per backfill run. `run_injury_season` loads a catalog only when the caller did not pass one. `MATCH_RATE` is `wired` |
| Scheduler | `backend/app/services/injury_report_ingest.py` | `ingest_fetch_results` loads one catalog and passes it to every `ingest_report` |
| Cache CLI | `backend/scripts/ingest_injury_reports.py` | Loads one catalog and passes it to `ingest_store` |
| Aliases and ties | `backend/app/services/injury_report_names.py` | Six aliases. Two or more candidates return `ambiguous` / `ambiguous_g_league` |
| Re-match | `backend/app/services/injury_report_match.py`, `backend/scripts/rematch_injury_reports.py` | Idempotent pass. A stored id is not cleared. `exact_other_season` may be replaced only by `exact_team_season` or `exact_season`. Dry run prints counts, including `kept=N` |
| Catalog error | `injury_report_ingest.py`, `injury_reports.py` | A database error while loading the catalog logs the error type and ingest continues with no catalog |
| Misses | `injury_report_monitor.py`, `absence.py`, `injury_report_names.py` | `ambiguous` counts with `unmatched`. `G-League` matches the feature check |
| Tests | `backend/tests/test_spo163_injury_name_matching.py` | Wiring, aliases, ambiguous vs unmatched, re-match |
| Existing tests | `test_spo151_qa_pr131.py`, `test_spo152_injury_report_monitoring.py`, `test_spo160_injury_report_backfill.py` | Two-candidate method is `ambiguous`. Scheduler source check looks inside `ingest_fetch_results`. Coverage marker is `wired`. The season spy expects one catalog |

## Why

`ingest_report` already knew how to fill a null `match_method`, but the three production callers never passed a catalog, so the insert left both columns null. Matching has to happen at those call sites. A later patch that guessed an id inside the insert would skip the catalog and the foreign key.

The printed report name and the catalog name fold to different keys for a few nicknames. The alias is a second key. It does not replace the printed name. A hyphen in a catalog last name already folds to the same key as a space, so a miss on a hyphenated report name means the stored catalog name is the short form. The alias points at that short form. If two catalog rows share the alias target, the step is a tie and the id stays null.

`jr` is still stripped, so two catalog players who fold to the same first and last name on the same team and season stay a tie and get no id. Two catalog rows with the same folded name also stay a tie. A later exact step is not tried. The id stays null, and a non-G-League tie stays on the review list, which is what a two-candidate miss already did.

## Tests

Throwaway Postgres 16 on `127.0.0.1:5441`. From `backend/`:

`DATABASE_URL=postgresql://test:test@127.0.0.1:5441/test python -m pytest`

Tests use synthetic names and synthetic ids. The alias table itself holds the nicknames, and the alias test checks each new pair the same way the older nickname tests do. No PDF, no player dump, and no unmatched-name list is committed. Logs in the new path print counts.

Checked on purpose:

- The backfill, the scheduler ingest, and the cache script each build the catalog once, and stored rows receive an id and a method.
- Each new alias resolves on that team and season. Two players who fold to the same alias target stay without an id.
- No candidate is `unmatched` / `unmatched_g_league`. Two candidates are `ambiguous` / `ambiguous_g_league`.
- Re-match dry run writes nothing and prints season counts. A real pass changes only the two match columns. The second pass updates zero rows. `held` stays `held`.
- `pg_constraint` has no check that mentions `match_method`.

## Follow-ups

- The 403 previous-hour fallback was not added. One real T file returned 403 while the previous hour existed, but the change is not small. Coverage and the done marker are keyed by the T URL. `test_only_decision_time_urls_are_requested` asserts that exact URL set. A second `fetch_urls` call changes request counts, the pause, and the 403 streak. Midnight rolls into the previous day's 11PM, and DST needs its own cases.
- Re-match was not run on a real database. From the repository root, `--dry-run` first:

```text
python -m backend.scripts.rematch_injury_reports --dry-run
python -m backend.scripts.rematch_injury_reports
```

- `unmatched_name_rate_alert` still returns `None`. `unresolved_name_count` counts `ambiguous` with `unmatched`.
- `INJURY_PDF_FETCH_ENABLED` stays off.

## Progress notes (for the docs PR)

SPO-163 wires `catalog_from_database` into the injury backfill, `scripts/ingest_injury_reports.py`, and `ingest_fetch_results`. The catalog is built once per run. New rows get `bdl_player_id` and `match_method`. `MATCH_RATE` is the word `wired`.

Six aliases map report nicknames onto the folded catalog name. A tie is `ambiguous` or `ambiguous_g_league` with a null id. No candidate stays `unmatched` or `unmatched_g_league`. `match_method` has no check constraint, so no migration was added after `007`.

From the repository root, `python -m backend.scripts.rematch_injury_reports` fills existing rows. It writes only `bdl_player_id` and `match_method` on the injury table, keeps a stored id when the new answer would clear it or name a different player, unless the stored method is `unmatched`, `unmatched_g_league`, `ambiguous`, `ambiguous_g_league`, or `exact_other_season` (`exact_other_season` is reopenable only for `exact_team_season` or `exact_season`, so a wrong cross-season id can be corrected and a near-name cannot replace it), skips `held`, and `--dry-run` writes nothing. It was not run against a real database. A catalog query error does not drop PDFs that were already fetched. `ambiguous` counts with `unmatched` as an unresolved name. `G-League` and `G League` use one check.

A previous-hour retry when a T PDF returns 403 was skipped. It would change the T-only URL contract, the done marker, and the fetcher's pause accounting.
