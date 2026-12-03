# SPO-170 — Show when the model has not beaten the line

- **Ticket:** SPO-170
- **Branch:** `feature/SPO-170-model-gate`
- **Base:** `dev` at `e1770da41c33ee4ec47a03df9f7e33334d0b8c06`
- **Backend:** `#147` merge `d2911d36bd2836a3e0779904240898ffab3cfe53` is on that tip

## What the files do

`model_gate` is a string reason on a daily pick, a prop read, a top read, and a bot pick. The frontend had no bot-pick schema, so nothing there was added. Zod was dropping the field on the three objects it does parse.

`frontend/lib/schemas.ts` keeps the string. A missing key or JSON null stays absent. The page does not invent "ineligible".

`frontend/lib/model-gate.ts` is the only place that reads the string. Missing stays quiet. `eligible` stays quiet. Any other present string, including a reason other than the default, becomes one sentence: "The model for this market hasn't beaten the line yet, so no model-based pick." The raw reason is not shown.

That sentence is added on the picks board, under the game-page read caption, and under an events-list top read. Hit rate, sample size, the combined percent, no-vig, and the slip buttons stay. Out still wins: the card stays dim, and the read still says "Listed Out. No model read."

## Checks

- `npx vitest run` — 98 files, 707 tests, passed
- `npx tsc --noEmit` — passed
- `npm run lint` — passed
- `npm run build` — passed (`next start`, not the dev server)

Removing the ineligible return made 6 of the new tests fail (10 still passed). Restoring it made all 16 pass again.

## Screenshots

Taken from `next start` against a local fixture. Projections are null in both modes, so the sentence follows the gate, not an empty projection.

- `docs/task-summaries/assets/SPO-170/picks-ineligible.png`
- `docs/task-summaries/assets/SPO-170/event-ineligible.png`
- `docs/task-summaries/assets/SPO-170/picks-eligible.png`
- `docs/task-summaries/assets/SPO-170/event-eligible.png`
