# SPO-161 — What the placeholder-opener flag can leak

The flag is off unless a person passes `--admit-placeholder-openers`. This note is why it stays off until a real timing check and an explicit OK.

## What could leak

T is tip minus 3 hours. A bettor at T does not know a line that was posted later.

BDL stores `snapshot_at` on an opening `game_odds_snapshots` row as `opened_at`. For games before roughly January 2026, that stamp is often the tip itself. Two different facts can hide behind the same stamp:

1. The line really opened much earlier, and BDL wrote the tip because it had no open time. Using it at T would add a pregame number the strict rule dropped. That is the signal we want to test.
2. The line was posted after T, or near tip, and BDL still wrote the tip. A line that late can include injuries and lineup news a bettor at T did not have. Using it as a feature at T is leakage. The model would look better on past games for a reason it cannot use on a live bet.

An exact-at-tip stamp is a placeholder, not a true time. Equality with `games.datetime_utc` does not prove the line was known at tip, and it does not prove the line was known at T. Tolerance is 0: the UTC instants must be equal. One microsecond later stays out. A NULL tip is not treated as a tip.

## How the flag contains the risk

- Default is off. A normal `build_dataset` run uses `snapshot_at <= T` only.
- The exception is only an opening `game_odds_snapshots` row, only when `snapshot_at` equals the real tip, and only when `games.date` is strictly before `--placeholder-era-before`. The era check uses `games.date`, not the tip's calendar day in UTC. A 22:00 America/New_York tip on 2025-12-31 is 03:00 UTC on 2026-01-01, and that game is still inside the era when the cutoff is 2026-01-01.
- The documented default of that date is `2026-01-01`. No measured cutoff is in `docs/decisions/SPO-138/data-model.md` or the SPO-138k task summary. Game-odds opener timing is still PENDING. Metadata sets `era_before_needs_confirmation` to true.
- `2026-01-01` itself is outside the era. A tip-stamped opener on that date or later stays out.
- Prop odds stay forbidden as features. `player_prop_snapshots` is rejected by name. `line_visible_at_t` does not receive the flag.
- Live and closing rows stay out, even when their timestamp is the tip.
- T itself does not move. Injury, lineup, and official-report cutoffs stay at T.
- The dataset metadata records whether the flag was on, the tolerance, the era date, and that the date is unconfirmed.

## What the ablation can and cannot show

`python -m app.ml.ablation_openers` scores `strict` (flag off), `flag_on`, and `naive_last10` on one shared row set. A lower MAE or Brier for `flag_on` can be signal from a line that was truly old, or leakage from a line that was actually late. The tool cannot tell those apart. The decision rule keeps the flag off even when every market's interval is entirely below 0.

The tool also cannot show that the era date is right. Coverage (how many validation rows gain a game-odds value) is a count of rows, not a proof that those stamps were pregame.

## What would reduce the risk

Run `docs/decisions/SPO-138/game-odds-opener-timing.sql` on the SPO-138 backfill. The useful check is the distribution of `snapshot_at - games.datetime_utc` for opening game-odds rows, by season and by month, not a prop probe. If a month stops being a pile of exact zeros and starts looking like a real open time (hours before tip, not equal to tip), that month is the measured cutoff. Replace `2026-01-01` only with that measurement. Re-run the ablation after that, and only turn the flag on with an explicit OK. Leave it off until then.
