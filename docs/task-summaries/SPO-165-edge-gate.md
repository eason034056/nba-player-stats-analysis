# SPO-165 — A model that has not beaten the line cannot feed a recommendation

- **Ticket:** SPO-165
- **Branch:** `feature/SPO-165-edge-gate`
- **Base:** `dev`
- **Record:** `data/model_eligibility.json`

## Path map

`scripts/agents/` is not in this tree. SPO-142 removed the planner, projection agent, scoring node, critic, synthesizer, and `state.py`. There is no LangGraph state to gate.

Two different things are called a model:

| Thing | Where | Reaches a user today? |
|---|---|---|
| Sklearn baseline | `backend/app/ml/` (`train_baseline.py`, `retrain_two_seasons.py`) | No. The package docstring says the API process must not import it. Nothing there writes `predictions`. This PR does not change that code. |
| Signal blend | `build_nba_signals` in `pick_signals.py` | Yes, on the board and on event reads. The projection term is zero in production because `projected_value` is null. |

Places a model number could be attached, and what this PR does:

| Path | Entry | Before | After |
|---|---|---|---|
| Daily board | `DailyAnalysisService._analyze_single_event` | Hard-coded null projection. The `projections` argument was discarded. | The metric number and minutes go through `gate_model_projection`. Ineligible markets stay null. |
| Signal blend on that pick | `_with_nba_signal_verdicts` → `build_nba_signals` | Uses `pick.projected_value`, which was null. | Uses the gated value. |
| Bot | `GET /api/picks/today` | Copies `projected_value` and `edge` from the daily pick. | Same copy, plus `model_gate`. |
| Event reads | `event_reads._read_for_player` | Passed `projected_value=None`. | Calls the same gate. A raw number is dropped unless the market is eligible. `model_gate` is on `PropRead`. |
| Top read | `best_top_reads` | Historical probability only. No projection fields. | Still no projection fields. `model_gate` is the live record's reason for that market. |
| Trainer | `backend/app/ml/` | Offline metrics. `hit_rate` on the checked-in real run is null. | Not edited. SPO-164 has not landed a record here, so every market ships closed. |

`build_nba_signals` itself does not read the record. Formula tests pass a raw `projected_value` and still see the projection term move. Serving code must pass the value `gate_model_projection` returned. A new route that calls `build_nba_signals` with a raw number would skip the gate. That is the residual hole.

## Design

Written before the code. Two shapes:

1. Put the JSON under `backend/app/ml/` and check it inside the trainer. The API would have to import the trainer package, which that package forbids. Rejected.
2. One serving module, `backend/app/services/model_eligibility.py`, loads `data/model_eligibility.json`. `gate_model_projection(league, market, projected_value, projected_minutes, line)` is the only function that copies a model number onto recommendation fields. Chosen.

The file sits in `data/` because the board already reads checked-in inputs from there (`nba_player_game_logs.csv`). The record is a serving input, not a fitted model.

Keys are league (`nba`, `wnba`) and the odds market key (`player_points`, not the CSV metric `points`). Each entry has `eligible`, `evidence`, and `recorded_at`. Evidence is null on every shipped row. A true entry must include `ticket_id`, `hit_rate`, `roi`, `ci` (two numbers, low then high), `n_dates`, and a non-empty `recorded_at`. A true flag with evidence missing is malformed, so it stays closed.

Missing file, unreadable file, unknown league, unknown market, or a malformed entry is ineligible. The function does not raise. The pick still returns. The reason string says which of those happened.

`MODEL_ELIGIBILITY_PATH` overrides the file. Tests use that. Production does not set it. In Docker, `/app/data/model_eligibility.json` is used when that file is present.

## What the shipped file contains

Fourteen odds markets, once under `nba` and once under `wnba`. All 28 entries are `eligible: false`, `evidence: null`, `recorded_at: null`.

Board markets plus the catalog markets the trainer knows: `player_points`, `player_rebounds`, `player_assists`, `player_threes`, `player_steals`, `player_blocks`, `player_frees_made`, `player_field_goals`, `player_points_rebounds`, `player_points_assists`, `player_rebounds_assists`, `player_points_rebounds_assists`, `player_double_double`, `player_triple_double`.

No market is marked eligible.

## Changes

| File | Change |
|---|---|
| `data/model_eligibility.json` | New. Every NBA and WNBA market closed. |
| `backend/app/services/model_eligibility.py` | New. `is_model_eligible` and `gate_model_projection`. Fail closed. |
| `backend/app/services/daily_analysis.py` | Daily-pick projection fields and the top-read reason go through the gate. |
| `backend/app/services/event_reads.py` | Event reads gate a raw projection before the blend. |
| `backend/app/services/pick_signals.py` | Docstring only. The blend function still does not read the record. |
| `backend/app/models/schemas.py` | `model_gate` on `DailyPick`, `PropRead`, and `TopRead`. |
| `backend/app/api/picks.py` | `model_gate` on `BotPick`, copied from the daily pick. |
| `backend/tests/test_spo165_model_gate.py` | New behavior tests. No network. No database. |
| `backend/tests/test_spo111_qa_review.py` | Top-read contract includes `model_gate`. |

`protected_namespaces` is empty on those four models so Pydantic accepts a field whose name starts with `model_`.

## Why

The recommendation should keep using history and the no-vig price until a recorded evaluation says the model beats the line on hit rate and ROI. The default is closed, so this PR does not turn a model on. WNBA and NBA are separate keys so opening one does not open the other.

## Tests

```
DATABASE_URL="" python -m pytest tests/test_spo165_model_gate.py tests/test_daily_analysis.py tests/test_pick_signals.py tests/test_spo135_qa.py tests/test_spo135_remove_sportsdataio.py tests/test_spo111_read_data.py tests/test_spo111_qa_review.py tests/test_spo121_bulk_reads.py -q
```

Result after the top-read contract update: the new file is 7 passed. The nearby files plus the contract test were 178 passed, 0 failed, in the last full run of that set (177 passed and 1 failed before the contract assertion learned the new key).

What the new tests check:

- Shipped file: every NBA market and every WNBA market is ineligible, evidence is null, and an unknown market or league is ineligible.
- A daily pick given a projection map (30 points, 32 minutes) matches a pick given no map: side `over`, historical probability `0.72`, blend `0.6763`, projection fields null, reason `ineligible: no recorded edge vs line`. Injury and rank keys on that map are still not copied.
- The same number on an event read does not change that read's blend (`0.6689` either way).
- A test-only record with NBA `player_points` eligible lets the number through (`has_projection` true, edge is value minus line, blend changes) and leaves WNBA `player_points` closed. The reverse record does not open the NBA pick.
- Missing, unreadable, and malformed records (including `eligible: true` with evidence null, and a true entry missing ROI) keep the number off the pick.
- The bot copies the reason. The projection sentence stays out of the reasoning until the market is eligible.
- Stored-snapshot event reads from the recorded points fixture carry the closed reason and still omit the projection signal key.

No UI files changed. Zod objects strip unknown keys, so the current screens ignore `model_gate`. Frontend can show it later. The field is on:

- `DailyPick.model_gate` (`GET /api/nba/daily-picks`)
- `PropRead.model_gate` (`GET /api/nba/events/{event_id}/reads`)
- `BotPick.model_gate` (`GET /api/picks/today`)
- `TopRead.model_gate` (events list `top_read`)

## Prove it works

Ran the daily-pick builder on the recorded points book, rewritten to Stephen Curry at 28.5 with both sides, and a projection map of 30 points and 32 minutes. `DATABASE_URL` was empty. No network.

```
plain_has False
plain_value None
plain_prob 0.72
plain_side over
plain_blend 0.6763
plain_gate ineligible: no recorded edge vs line
blocked_has False
blocked_value None
blocked_edge None
blocked_minutes None
blocked_blend 0.6763
blocked_gate ineligible: no recorded edge vs line
blend_unchanged True
history_unchanged True
read_gate ineligible: no recorded edge vs line
read_blend_with_number 0.6689
read_blend_without_number 0.6689
read_blend_unchanged True
```

The line "CSV loaded [nba], total 573 players" is the game-log file used for defense ranks. The odds body is the checked-in fixture.

## Mutation check

Both edits were reverted. The tree matches the tests above.

1. Flipped shipped `nba.player_points` to `eligible: true` with a complete evidence block. `test_shipped_record_closes_every_market` failed (`assert entry == closed`). `test_default_record_drops_a_model_number_on_every_recommendation_path` failed (`assert True is False` on `has_projection`).
2. Removed the ineligible return inside `gate_model_projection` so any finite number was treated as eligible. The daily-pick test failed (`assert True is False`). The bot test failed (`assert 30.0 is None`).

## Blast radius

The safety fact: an ineligible record strips the model number before it is stored or blended, so the historical side, the historical probability, and `combined_probability` match a run with no model number. Proven by the script above and by `test_default_record_drops_a_model_number_on_every_recommendation_path`.

Checked and left alone:

- `build_nba_signals(projected_value=27.5)` still changes the blend. That is the formula test in `test_spo135_qa.py`, not a serving path. It passed.
- Injury, team, and rank keys on the old projection map are still not copied. `test_projection_extras_are_not_copied` and `test_a_passed_projection_map_does_not_fill_edge` passed.
- Trainer files under `backend/app/ml/` are not in the diff.
- Frontend files are not in the diff.

Not run: `tests/test_spo132b_optional_vpc.py::TestVpcIdConsole`. Three tests there fail the same way on a clean `origin/dev`. This PR does not touch that code.

## pstack steps

| Step | Result |
|---|---|
| how | Ran. One read-only pass mapped the paths in the table above. `scripts/agents/` is absent. The sklearn trainer does not serve picks. |
| architect | Ran before code. Chose the serving module plus `data/model_eligibility.json`. Rejected putting the record inside `backend/app/ml`. |
| test behavior, not implementation | Ran. Tests assert projection fields, blend, side, and the reason string. They do not assert private call order. |
| prove it works | Ran. Output is in the section above. |
| blast radius | Ran. The safety fact is proven by the same comparison. Nearby pick tests passed. |
| Mutation | Ran. Both breaks went red. Both were reverted. |

The slash-command forms of these skills are not installed on this machine. The steps were read from the skill files and executed as written above.

## Follow-ups

- Frontend: read `model_gate` on the four payloads above. This PR does not change the UI.
- When SPO-164 records a market that beat the line, edit that one entry. A true entry needs the evidence fields. Do not flip the default in code.
- A new serving caller of `build_nba_signals` must pass `gate_model_projection(...).projected_value`, not a raw model number.

## Progress notes (for the docs PR)

SPO-165 adds a fail-closed gate. `data/model_eligibility.json` marks every NBA and WNBA prop market ineligible. Daily picks, event reads, bot picks, and top reads drop a model number unless that record says the market beat the line, and they carry `model_gate`. With the shipped file, recommendations stay on the current history-and-price behavior. The trainer was not changed. The UI was not changed. Frontend can show `model_gate` later.
