# SPO-169: gate should-fixes

- **Ticket:** SPO-169
- **Branch:** `feature/SPO-169-gate-should-fixes`
- **Base:** `dev` (`e1770da`, which contains #147 at `d2911d3`)

## Summary

A cached daily pick and a cached event read now read `data/model_eligibility.json` again before the response is returned. Closing a market hides `projected_value` and `edge` on the next read. It clears `combined_probability` and `tier` only when that cached item stored a projection signal or a `projected_value`. A blend that never used the model number stays. The load cache keys on the sha256 of the file bytes, does not store a failed read, and is locked with a cap of 16. Entry and evidence objects must have exactly the required keys. `build_nba_signals` asks the record itself, and it appends the projection signal only when that number is used. `_read_for_player` and `best_top_reads` take the caller's league. The record path checks `/app/data` and the checkout `data/` directory. The points-board test copies a recorded Under.

No market in `data/model_eligibility.json` was opened. `model_gate` is still a string with the same seven values.

## Changes

| File | Change |
|---|---|
| `backend/app/services/model_eligibility.py` | Exact key sets. Content-hash cache, no failed reads, lock, cap 16. Path candidates for the image and the checkout. `market_closed_after_cache`. `cached_blend_used_projection`. |
| `backend/app/services/daily_analysis.py` | Cache hits re-gate each pick. The blend is cleared only when the cached pick used the model number. `best_top_reads` and `load_stored_top_reads` take `league`. |
| `backend/app/services/event_reads.py` | Cache hits re-gate each read. The blend is cleared only when a projection signal was stored. `league` is passed from `get_event_reads` into `_read_for_player`. |
| `backend/app/services/pick_signals.py` | `build_nba_signals` calls `gate_model_projection`. A used number adds the projection signal. |
| `backend/app/api/nba.py` | The NBA routes pass `league="nba"` into top reads and event reads. |
| `backend/app/models/schemas.py` | TopRead docstring indent. Signal text says the projection slot appears only when the record allows it. |
| `backend/tests/test_spo165_qa_gaps.py` | QA gap file. The five xfail marks are removed. |
| `backend/tests/test_spo169_gate_should_fixes.py` | File-flip cache tests, blend gate, keep-blend cases, WNBA league, image path, cache cap, recorded Under, extra evidence key, no null projection slot. |
| `backend/tests/test_spo169_qa_pr157.py` | Review probes. The first commit is the file as given. The follow-up retargets the three assertions that required a null blend when no projection was stored. |
| `backend/tests/test_spo169_qa2_pr157.py` | Second review probes. A stored `projected_value` of 0.0, and a projection signal whose value is 0, still clear the blend. |
| `backend/tests/test_spo165_model_gate.py` | The second outcome is the recorded FanDuel Under. An open market includes the projection signal. |
| `backend/tests/test_spo135_qa.py` | The projection-math test opens `player_points` in a temp record so the number is allowed. |
| `docs/task-summaries/SPO-169-gate-should-fixes.md` | This note. |

## Why

The gate used to run only while a payload was built. Redis then served that payload for 15 minutes (daily picks) or 60 seconds (event reads). Closing the file did not change a hit. The load cache also treated path, mtime, and size as the identity of the file, and it stored failed parses, so a same-size rewrite or a chmod back to readable could keep the old answer. Subset checks (`<=`) treated an extra key as valid.

`build_nba_signals` trusted its caller. A new caller could pass a raw number and move the blend while the record was closed. The projection slot stayed off even when the number was used.

`_read_for_player` and `best_top_reads` always asked the NBA row. A WNBA record could not apply.

In the image, `parents[3]` of `/app/app/services/model_eligibility.py` is `/`, so the old fallback was `/data/model_eligibility.json`. The Dockerfile copies the file to `/app/data`. The resolver now tries `/app/data` and both parent depths, and returns a missing path when none of them exist.

## Item results

1. **Re-gate on read.** Done. Both cache hits call the record. A market that was `eligible` and is now closed drops projection fields. `combined_probability` and `tier` become null only when the cached item has a `projection` signal or a stored `projected_value`. Otherwise those two fields stay, and `model_gate` is refreshed. The Redis body is not rewritten.
2. **Exact keys.** Done. `set(entry) != _ENTRY_KEYS` and `set(raw) != _EVIDENCE_KEYS`. An extra key on the entry or on the evidence block is `ineligible: malformed eligibility entry`.
3. **Load cache.** Done. Key is `(resolved path, sha256 of the bytes)`. Missing files, permission errors, and bad JSON are not stored. `threading.Lock` guards the dict. Cap is 16, oldest success dropped first.
4. **`build_nba_signals`.** Done. It calls `gate_model_projection`. When the returned number is not null and the line is finite, the projection signal is appended after the four fixed signals. A missing line does not add a null slot. The SPO-165 assertion that an open market omits that slot was updated to require the slot. That assertion described the old hole.
5. **League.** Done. The NBA route passes `league="nba"`. `best_top_reads(..., league="wnba")` and `_read_for_player(..., league="wnba")` read the WNBA row. Daily analysis still rejects `wnba` before the gate, because the odds provider only registers NBA.
6. **Path.** Done. Order is `MODEL_ELIGIBILITY_PATH`, then `/app/data/model_eligibility.json`, then `parents[2]/data`, then `parents[3]/data`. The first file wins. If none exist, the last candidate is returned and the read is `ineligible: eligibility record missing`.
7. **Fixture.** Done. No invented Under. `test_spo165_model_gate._books` copies `odds_api_event_odds__player_points.json` bookmakers[0].markets[0].outcomes[1], which is FanDuel's recorded Dyson Daniels Under (`name` Under, `price` -113). Only `description` and `point` are rewritten, the same way `derive_line_board` rewrites the Over.

## Tradeoff

The cached payload does not include the book prices or the game log, so a hit cannot rebuild the blend without the model term. When the cached item used the model number and the record is no longer eligible, `combined_probability` and `tier` become null. `select_daily_picks` then drops that pick from the published board unless the player is Out, until the cache misses. A blend that never used the number stays, so that pick stays on the board. The stored historical `probability` is left as it was. A cache miss was the other option. It would rebuild the blend, and it would also call the odds path. The QA test stubs only the cache read and expects the pick back with the number removed, so the hit is re-gated in place.

A cache written while the market was already closed keeps its blend. Opening a market does not invent a number that was not stored.

## Tests

Before the fix, `DATABASE_URL="" python -m pytest tests/test_spo165_qa_gaps.py --runxfail` was 5 failed, 26 passed. The five failures were chmod-back, same-size rewrite, extra keys, cached daily pick (`30.0 is None`), and cached event read (`eligible` stayed).

After the fix, from `backend/`:

- `DATABASE_URL="" python -m pytest tests/test_spo165_qa_gaps.py tests/test_spo169_gate_should_fixes.py tests/test_spo165_model_gate.py tests/test_spo135_qa.py::test_missing_projection_adds_zero_and_stays_in_unit_interval`: 47 passed.
- The earlier full-suite note of 2615 passed was short by two tests added after that run. Before this review round the count was **2617 passed, 17 skipped, 4 xfailed**.
- Full `python -m pytest` with `DATABASE_URL` set to a throwaway Postgres 16 on `127.0.0.1:5441`, after this review round: **2630 passed, 17 skipped, 4 xfailed**. The four xfails are pre-existing (`test_spo104_qa_review.py` three NaN cases, `test_spo132e_qa_verify_edges.py` one uuid case).
- `TestVpcIdConsole` skipped 3 because `terraform` is not on PATH. It did not fail in this run.
- `ruff check . --select E9,F63,F7,F82`: passed.
- Frontend was not run. No frontend file changed.

### Mutation check

Restored the old subset checks (`_ENTRY_KEYS <= set(entry)` and `_EVIDENCE_KEYS <= set(raw)`) and reran `test_extra_keys_fail_closed`. It failed: `assert True is False` (the extra-key entry stayed eligible). Restored the exact-set checks. The same test then passed. The cache-flip test stayed green during that mutation, which only touches key checks.

Review round: forced the old rule (null the blend whenever the cached gate was `eligible` and the live gate is not). `test_closing_the_file_keeps_a_daily_blend_that_never_used_a_projection` failed (`None == 0.72`), `test_closing_the_file_keeps_an_event_blend_that_never_used_a_projection` failed the same way, and `test_cached_event_read_reason_follows_the_file` failed (`None == 0.8`). Restored the `used_model` check. Those three then passed.

Second review: the new probes passed with no code change. `projected_value is not None` already treats 0.0 as used. Replacing that with a truthiness check made `test_projected_value_zero_still_counts_as_a_used_projection` and `test_missing_signals_keep_the_blend_unless_a_projected_value_is_stored` fail (`0.66 is None`). Restored `is not None`. The docstring now says the blend and tier are cleared only when a projection was used, and otherwise only `model_gate` is refreshed.

The pre-fix `--runxfail` run is the red result for the cache, the hash, and the failed-read cases.

## pstack steps

| Step | Result |
|---|---|
| poteto-mode playbook | Bug fix. Failing tests landed in `f397670` before the fix. |
| how | Read-only walkthrough of the gate, both caches, `build_nba_signals`, the Docker path, and the Under fixture. Cache hits did not re-read the file. |
| architect | Two shapes. Rebuild on disagreement, or re-gate the hit and drop the blend. Chose re-gate, because the QA cache tests do not stub a rebuild and the cache body cannot rebuild the blend. |
| principle-prove-it-works | Full backend pytest against Postgres 16 on port 5441, plus `DATABASE_URL=""` on the gate tests. Ruff as in CI. |
| principle-fix-root-causes | The stale number starts at the cache return, not at a shorter TTL. Both return sites re-gate. |
| principle-test-behavior-not-implementation | Assertions are on `projected_value`, `edge`, `model_gate`, `combined_probability`, and the signal keys. |
| principle-laziness-protocol | Reused `gate_model_projection`. Did not add a second gate type. |
| principle-sequence-verifiable-units | Gap tests committed first, then the fix. |
| tdd | `--runxfail` showed the five failures, then the fix made them pass. |
| reflect | See below. No skill file was edited. |
| deslop | Diff scanned. No em dash and no banned wording in the new text. |

## Reflect

Accepted: none. The session did not find a durable correction that an existing skill lacks.

Rejected: "always rebuild a cache when eligibility changes." The QA tests require a hit to return the stored pick with the number removed, and a rebuild calls odds. That belongs in this ticket's tradeoff, not in a skill.

Backlog: none.

## Progress notes (for the docs PR)

SPO-169 makes a closed market take effect on the next cache read. Daily picks (15 min) and event reads (60 s) re-apply `data/model_eligibility.json`. A blend is cleared only when the cached item used the model number, including a stored 0.0. The load cache uses a content hash and does not remember a failed read. Extra keys fail closed. `build_nba_signals` reads the record. League is passed through. The image path resolves to `/app/data`. The points test uses a recorded Under. No market was opened. Frontend Zod stripping of `model_gate` stays on SPO-170. The event-reads Redis key is still league-blind and must be fixed before WNBA.

## Follow-ups

- SPO-170 owns the frontend Zod schemas that strip `model_gate`.
- A published board pick whose cached blend used a projection disappears from `select_daily_picks` when the market is closed, until the cache misses. The number is hidden. The pick is not rebuilt in place. A blend that never used a projection stays.
- Direct readers of the Redis JSON still see the old payload until the TTL. The API paths re-gate.

## Open questions

The event-reads Redis key ignores league (`nba:event-reads:v2:...`). `load_stored_top_reads(league="wnba")` raises in the cache-key helper. Both are unchanged. The league-blind cache key must be fixed before WNBA.

Exact keys and the `OSError` fallthrough on `/app/data` are unchanged. An extra metadata key still fails closed. A stat error on `/app/data` tries the next candidate.
