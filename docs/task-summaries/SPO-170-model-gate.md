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

## Follow-up after review

The Today page only attached the sentence when the card fell back to the events `top_read`. A stored daily pick still showed Strong play and 72% with no sentence. The featured reads had no note field at all. Both paths now use `modelIneligibleCopy` on the read that is actually on the card. An Out player still does not get the sentence.

The 72% and the Strong play badge come from `combined_probability`, not the 51% hit rate. The gate only removes the projection from that blend, so a bar labeled Model next to the sentence was wrong. When the gate is closed, that bar says Combined. When the gate is `eligible` or missing, the game page still says Model. Picks, Today, and the context menu had no Model word. They now show Combined only when the gate is closed, and they stay unlabeled otherwise. The badge is unchanged.

The other-side button does not print the word Model. What it saves is decided by `OtherSideSource`. The only values were `model` and `history`. `history` would drop `combined_probability` and print a History heading for a number that is still 1 − 0.724. The slip totals already call a combined probability `blend`. That word was added to `OtherSideSource`. `otherSideStoresBlend` is the only reader, and it stores the complement for both `model` and `blend`. A closed gate saves `blend`. An open or missing gate still saves `model`. The context menu's reverse percent is still 1 − the hit rate. It is not this button, and it does not say Model.

A `model_gate` that is not a string used to reject the whole daily-picks or event-reads body. `.catch(undefined)` would load the list, but the field would look missing, the sentence would stay hidden, and the bar would still say Model. The review tests also require that bad value to count as ineligible. The soft schema catches it as `ineligible: malformed eligibility entry`. The list loads, and the card shows the sentence and Combined. A top read still uses the strict schema, so one bad value becomes null and the rest of the slate stays.

Bot picks and the agent chat Model label were left alone.

Two assertions in the review file could not both pass. One required the Model label, 72%, and Strong play. The next one required the bar and the badge to disappear. The file now locks the choice in this ticket: keep the badge and the 72%, and change the label to Combined.

## Checks after the follow-up

- `npx vitest run` — 100 files, 725 tests, passed
- `npx tsc --noEmit` — passed
- `npm run lint` — passed
- `npm run build` — passed, then `next start` on port 3010

Turning the rules off, one at a time:

- Today game card note only on the events fallback: the stored-pick sentence test failed. Restored.
- Featured note forced to null: the featured sentence test failed. Restored.
- Bar label forced to Model: five label tests failed. Restored.
- Other-side source forced to model: the blend test failed. Restored.
- Soft catch removed: four non-string tests failed. Restored.
- `null` classified as ineligible: the direct null test failed. Restored.

Backend pytest was not run. This follow-up does not change the backend.

## Screenshots after the follow-up

Retaken from `next start` against a local fixture. Hit rate is 0.51. Combined probability is 0.724. Projections are null. The ineligible shots show the sentence and Combined, and they do not show Model. The eligible game page still says Model and has no sentence.

- `docs/task-summaries/assets/SPO-170/picks-ineligible.png`
- `docs/task-summaries/assets/SPO-170/event-ineligible.png`
- `docs/task-summaries/assets/SPO-170/picks-eligible.png`
- `docs/task-summaries/assets/SPO-170/event-eligible.png`
- `docs/task-summaries/assets/SPO-170/today-ineligible-pick.png` — Today, from a stored daily pick, not the events fallback. The card shows 72% and Strong play, so the pick won over the 51% top read, and the sentence is on both the featured read and the game card.

## Progress notes (for the docs PR)

SPO-170 follow-up: a stored Today pick now shows the no-model sentence, a closed gate labels the blend Combined, and a non-string `model_gate` no longer drops the whole list. The Strong play badge is unchanged. Bot picks and agent chat are still open.
