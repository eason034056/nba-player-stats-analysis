/**
 * Extra checks for SPO-170. Objects are parsed with the Zod schemas, so
 * the values are the same types the pages use. No external API is mocked.
 */
import { describe, expect, it } from "vitest";

import { buildOurRead } from "@/lib/event-page";
import {
  MODEL_INELIGIBLE_COPY,
  modelGateStatus,
  modelIneligibleCopy,
} from "@/lib/model-gate";
import { buildPickRows } from "@/lib/picks-board";
import {
  dailyPickSchema,
  dailyPicksResponseSchema,
  eventReadsResponseSchema,
  nbaEventSchema,
  propReadSchema,
  type DailyPick,
} from "@/lib/schemas";
import { todayGames } from "@/lib/today-board";
import nbaPicksFixture from "@/test/fixtures/picks/nba-daily-picks.json";

const MESSAGE = MODEL_INELIGIBLE_COPY;

/** Every reason `backend/app/services/model_eligibility.py` can emit. */
const BACKEND_REASONS = [
  "eligible",
  "ineligible: no recorded edge vs line",
  "ineligible: eligibility record missing",
  "ineligible: eligibility record unreadable",
  "ineligible: unknown league",
  "ineligible: unknown market",
  "ineligible: malformed eligibility entry",
] as const;

const rawPick = {
  player_name: "Bam Adebayo",
  player_team: "Heat",
  player_team_code: "MIA",
  event_id: "evt-mia-bos",
  home_team: "Miami Heat",
  away_team: "Boston Celtics",
  commence_time: "2026-11-11T00:30:00Z",
  metric: "points",
  threshold: 18.5,
  direction: "over",
  probability: 0.51,
  n_games: 22,
  bookmakers_count: 4,
  all_lines: [18.5],
  has_projection: false,
  projected_value: null,
  projected_minutes: null,
  edge: null,
  opponent_rank: null,
  opponent_position_rank: null,
  injury_status: null,
  lineup_confirmed: null,
  tier: "Strong play" as const,
  combined_probability: 0.724,
  p_over: null,
  p_under: null,
};

function pickWith(modelGate?: string | null): DailyPick {
  if (modelGate === undefined) return dailyPickSchema.parse(rawPick);
  return dailyPickSchema.parse({ ...rawPick, model_gate: modelGate });
}

function ourRead(pick: DailyPick) {
  return buildOurRead({
    player: pick.player_name,
    marketName: "Points",
    market: "player_points",
    binary: false,
    eventId: pick.event_id,
    homeTeam: pick.home_team,
    awayTeam: pick.away_team,
    commenceTime: pick.commence_time,
    team: pick.player_team_code,
    position: null,
    line: pick.threshold,
    pick,
    consensus: null,
    last10: [],
    history: null,
    league: "nba",
    read: null,
  });
}

describe("classifier contract", () => {
  it("treats null and undefined as missing, and never returns the raw reason", () => {
    expect(modelGateStatus(null)).toBe("missing");
    expect(modelGateStatus(undefined)).toBe("missing");
    expect(modelIneligibleCopy(null)).toBeNull();
    expect(modelIneligibleCopy(undefined)).toBeNull();
  });

  it("classifies every backend reason, and an unknown future string fails closed", () => {
    for (const reason of BACKEND_REASONS) {
      const copy = modelIneligibleCopy(reason);
      if (reason === "eligible") {
        expect(modelGateStatus(reason)).toBe("eligible");
        expect(copy).toBeNull();
      } else {
        expect(modelGateStatus(reason)).toBe("ineligible");
        expect(copy).toBe(MESSAGE);
        expect(copy).not.toContain("ineligible:");
      }
    }
    for (const future of ["pending", "Eligible", " eligible", "eligible ", "eligible: recorded"]) {
      expect(modelGateStatus(future)).toBe("ineligible");
      expect(modelIneligibleCopy(future)).toBe(MESSAGE);
    }
  });

  it("counts an empty string as ineligible and shows the fixed sentence", () => {
    expect(modelGateStatus("")).toBe("ineligible");
    expect(modelGateStatus("   ")).toBe("ineligible");
    expect(modelIneligibleCopy("")).toBe(MESSAGE);
    expect(modelIneligibleCopy("   ")).toBe(MESSAGE);
    expect(pickWith("").model_gate).toBe("");
    expect(ourRead(pickWith("")).modelNote).toBe(MESSAGE);
  });
});

describe("parsed payloads", () => {
  it("keeps an older fixture that omits model_gate", () => {
    const parsed = dailyPicksResponseSchema.parse(nbaPicksFixture);
    expect(parsed.picks[0]?.model_gate).toBeUndefined();
    expect(parsed.picks[0]?.projected_value).toBe(20.4);
  });

  it("gap: a non-string model_gate does not reject the whole daily-picks body", () => {
    const parsed = dailyPicksResponseSchema.safeParse({
      date: "2026-11-10",
      analyzed_at: "2026-11-10T18:00:00Z",
      total_picks: 1,
      picks: [{ ...rawPick, model_gate: { reason: "ineligible: unknown market" } }],
    });
    expect(parsed.success).toBe(true);
    if (!parsed.success) return;
    expect(modelGateStatus(parsed.data.picks[0]?.model_gate)).toBe("ineligible");
  });

  it("gap: a non-string model_gate does not reject the whole event-reads body", () => {
    const parsed = eventReadsResponseSchema.safeParse({
      event_id: "evt-mia-bos",
      source: "snapshot",
      reads: [
        {
          player: "Bam Adebayo",
          market: "player_points",
          line: 18.5,
          side: "over",
          combined_probability: 0.62,
          tier: "Playable",
          model_gate: 0,
        },
      ],
    });
    expect(parsed.success).toBe(true);
    if (!parsed.success) return;
    expect(modelGateStatus(parsed.data.reads[0]?.model_gate)).toBe("ineligible");
  });

  it("nulls only that top read when model_gate is not a string", () => {
    const event = nbaEventSchema.parse({
      event_id: "evt-mia-bos",
      sport_key: "basketball_nba",
      home_team: "Miami Heat",
      away_team: "Boston Celtics",
      commence_time: "2026-11-11T00:30:00Z",
      top_read: {
        player: "Bam Adebayo",
        market: "player_points",
        side: "over",
        line: 18.5,
        probability: 0.72,
        model_gate: false,
      },
    });
    expect(event.top_read).toBeNull();
  });

  it("keeps a posted read reason and does not show it raw", () => {
    const read = propReadSchema.parse({
      player: "Bam Adebayo",
      market: "player_points",
      line: 18.5,
      side: "over",
      model_gate: "ineligible: unknown league",
    });
    expect(read.model_gate).toBe("ineligible: unknown league");
    expect(modelIneligibleCopy(read.model_gate)).toBe(MESSAGE);
  });
});

describe("card face next to the sentence", () => {
  it("paints 72% and Strong play from combined_probability, not the 51% hit rate", () => {
    const pick = pickWith("ineligible: no recorded edge vs line");
    const row = buildPickRows([pick], "nba", "2026-11-10")[0];
    expect(row?.modelNote).toBe(MESSAGE);
    expect(row?.probabilityText).toBe("72%");
    expect(row?.tierShort).toBe("Strong play");
    expect(row?.barPercent).toBeCloseTo(72.4);

    const model = ourRead(pick);
    expect(model.modelNote).toBe(MESSAGE);
    expect(model.tier?.label).toBe("Strong play");
    expect(model.caption).toContain("Combined probability 72%");
    expect(model.caption).toContain("Historical hit rate 51%");
    expect(model.bar?.sourceLabel).toBe("Combined");
    expect(model.bar?.overText).toBe("72%");
  });

  it("gap: an ineligible read keeps the badge and drops the Model label", () => {
    const pick = pickWith("ineligible: no recorded edge vs line");
    const row = buildPickRows([pick], "nba", "2026-11-10")[0];
    const model = ourRead(pick);
    expect(row?.tierShort).toBe("Strong play");
    expect(row?.probabilityText).toBe("72%");
    expect(row?.rateLabel).toBe("Combined");
    expect(model.tier?.label).toBe("Strong play");
    expect(model.bar?.sourceLabel).toBe("Combined");
    expect(model.bar?.sourceLabel).not.toBe("Model");
  });
});

describe("today board when the card comes from a daily pick", () => {
  it("gap: an ineligible daily pick still shows the sentence on the game card", () => {
    const event = nbaEventSchema.parse({
      event_id: "evt-mia-bos",
      sport_key: "basketball_nba",
      home_team: "Miami Heat",
      away_team: "Boston Celtics",
      commence_time: "2026-11-11T00:30:00Z",
      top_read: {
        player: "Bam Adebayo",
        market: "player_points",
        side: "over",
        line: 18.5,
        probability: 0.51,
        model_gate: "ineligible: no recorded edge vs line",
      },
    });
    const games = todayGames([event], [pickWith("ineligible: no recorded edge vs line")], "nba", "2026-11-10");
    expect(games[0]?.topSource).toBe("picks");
    expect(games[0]?.tier?.label).toBe("Strong play");
    expect(games[0]?.topProbabilityText).toBe("72%");
    expect(games[0]?.modelNote).toBe(MESSAGE);
  });
});
