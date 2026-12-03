/**
 * Second-pass checks for SPO-170 at 89e7abe.
 * Parsed objects go through the Zod schemas. No external API is mocked.
 */
import { describe, expect, it } from "vitest";

import {
  buildOurRead,
  eventPlayerRows,
  nbaOtherSideProbability,
  otherSideStoresBlend,
} from "@/lib/event-page";
import { modelGateStatus, modelIneligibleCopy, probabilitySourceLabel } from "@/lib/model-gate";
import {
  dailyPickSchema,
  dailyPicksResponseSchema,
  eventReadsResponseSchema,
  eventsResponseSchema,
  type DailyPick,
} from "@/lib/schemas";
import { todayGames, todayReads } from "@/lib/today-board";

const CLOSED = "ineligible: malformed eligibility entry";
const MESSAGE =
  "The model for this market hasn't beaten the line yet, so no model-based pick.";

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

const goodPick = { ...rawPick, player_name: "Jayson Tatum", model_gate: "eligible" };

const badValues = {
  object: { reason: "eligible" },
  number: 0,
  array: ["eligible"],
  boolean: true,
} as const;

function envelope(picks: unknown[]) {
  return {
    date: "2026-11-10",
    analyzed_at: "2026-11-10T18:00:00Z",
    total_picks: picks.length,
    picks,
  };
}

function readBody(modelGate: unknown) {
  return {
    event_id: "evt-mia-bos",
    source: "snapshot" as const,
    reads: [
      {
        player: "Bam Adebayo",
        market: "player_points",
        line: 18.5,
        side: "over" as const,
        combined_probability: 0.724,
        tier: "Strong play" as const,
        model_gate: modelGate,
      },
      {
        player: "Jayson Tatum",
        market: "player_points",
        line: 27.5,
        side: "under" as const,
        model_gate: "eligible",
      },
    ],
  };
}

function pickWith(modelGate: string): DailyPick {
  return dailyPickSchema.parse({ ...rawPick, model_gate: modelGate });
}

describe("non-string model_gate fails closed without dropping the list", () => {
  it.each(Object.entries(badValues))(
    "keeps a daily-picks body when model_gate is a %s",
    (_name, value) => {
      const parsed = dailyPicksResponseSchema.safeParse(
        envelope([{ ...rawPick, model_gate: value }, goodPick]),
      );
      expect(parsed.success).toBe(true);
      if (!parsed.success) return;
      expect(parsed.data.picks).toHaveLength(2);
      expect(parsed.data.picks[0]?.model_gate).toBe(CLOSED);
      expect(parsed.data.picks[1]?.model_gate).toBe("eligible");
      expect(modelGateStatus(parsed.data.picks[0]?.model_gate)).toBe("ineligible");
      expect(modelIneligibleCopy(parsed.data.picks[0]?.model_gate)).toBe(MESSAGE);
      expect(modelIneligibleCopy(parsed.data.picks[0]?.model_gate)).not.toContain("ineligible:");
      expect(probabilitySourceLabel(parsed.data.picks[0]?.model_gate)).toBe("Combined");
    },
  );

  it.each(Object.entries(badValues))(
    "keeps an event-reads body when model_gate is a %s",
    (_name, value) => {
      const parsed = eventReadsResponseSchema.safeParse(readBody(value));
      expect(parsed.success).toBe(true);
      if (!parsed.success) return;
      expect(parsed.data.reads).toHaveLength(2);
      expect(parsed.data.reads[0]?.model_gate).toBe(CLOSED);
      expect(parsed.data.reads[1]?.model_gate).toBe("eligible");
      expect(modelGateStatus(parsed.data.reads[0]?.model_gate)).toBe("ineligible");
    },
  );

  it("leaves JSON null and a missing key absent", () => {
    const parsed = dailyPicksResponseSchema.parse(
      envelope([{ ...rawPick, model_gate: null }, rawPick]),
    );
    expect(parsed.picks[0]?.model_gate).toBeUndefined();
    expect(parsed.picks[1]?.model_gate).toBeUndefined();
    expect(modelGateStatus(null)).toBe("missing");
    expect(modelGateStatus(parsed.picks[0]?.model_gate)).toBe("missing");
    expect(modelIneligibleCopy(parsed.picks[0]?.model_gate)).toBeNull();
  });
});

describe("a bad top_read gate nulls only that read", () => {
  it.each(Object.entries(badValues))("drops the read when model_gate is a %s", (_name, value) => {
    const parsed = eventsResponseSchema.parse({
      date: "2026-11-10",
      events: [
        {
          event_id: "evt-bad",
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
            model_gate: value,
          },
        },
        {
          event_id: "evt-good",
          sport_key: "basketball_nba",
          home_team: "Miami Heat",
          away_team: "Boston Celtics",
          commence_time: "2026-11-11T01:00:00Z",
          top_read: {
            player: "Jayson Tatum",
            market: "player_points",
            side: "under",
            line: 27.5,
            probability: 0.6,
            model_gate: "ineligible: unknown market",
          },
        },
      ],
    });
    expect(parsed.events).toHaveLength(2);
    expect(parsed.events[0]?.top_read).toBeNull();
    expect(parsed.events[1]?.top_read?.model_gate).toBe("ineligible: unknown market");
    expect(parsed.events[1]?.top_read?.player).toBe("Jayson Tatum");
  });
});

describe("closed-gate labels on Today and the player rail", () => {
  it("shows the sentence and Combined on a stored daily pick, and 72% is the blend", () => {
    const pick = pickWith("ineligible: no recorded edge vs line");
    const event = {
      event_id: "evt-mia-bos",
      sport_key: "basketball_nba",
      home_team: "Miami Heat",
      away_team: "Boston Celtics",
      commence_time: "2026-11-11T00:30:00Z",
      top_read: {
        player: "Bam Adebayo",
        market: "player_points",
        side: "over" as const,
        line: 18.5,
        probability: 0.51,
        model_gate: "eligible",
      },
    };
    const events = eventsResponseSchema.parse({ date: "2026-11-10", events: [event] });
    const games = todayGames(events.events, [pick], "nba", "2026-11-10");
    expect(games[0]?.topSource).toBe("picks");
    expect(games[0]?.modelNote).toBe(MESSAGE);
    expect(games[0]?.rateLabel).toBe("Combined");
    expect(games[0]?.topProbabilityText).toBe("72%");
    expect(games[0]?.tier?.label).toBe("Strong play");
    const [featured] = todayReads([pick], "nba", "2026-11-10");
    expect(featured?.modelNote).toBe(MESSAGE);
    expect(featured?.rateLabel).toBe("Combined");
    expect(featured?.probabilityText).not.toBe("51%");
  });

  it("does not print Model on the player rail for a closed gate", () => {
    const pick = pickWith("ineligible: no recorded edge vs line");
    const row = eventPlayerRows({
      suggested: [],
      picks: [pick],
      metric: "player_points",
      eventId: pick.event_id,
      selectedName: pick.player_name,
      postedLine: pick.threshold,
      awayLineup: null,
      homeLineup: null,
      awayAbbr: "BOS",
      homeAbbr: "MIA",
      league: "nba",
    })[0];
    expect(row?.leanText).toBe("O 72% Strong play");
    expect(row?.leanText).not.toContain("Model");
    expect(row?.leanText).not.toContain("51%");
  });
});

describe("other-side blend tag is not persisted", () => {
  it("stores the complement for blend and model, and history does not", () => {
    expect(otherSideStoresBlend("blend")).toBe(true);
    expect(otherSideStoresBlend("model")).toBe(true);
    expect(otherSideStoresBlend("history")).toBe(false);
    const closed = nbaOtherSideProbability(0.724, 0.49, "ineligible: unknown league");
    expect(closed).toEqual({ probability: expect.closeTo(1 - 0.724), source: "blend" });
    const open = nbaOtherSideProbability(0.724, 0.49, "eligible");
    expect(open?.source).toBe("model");
    expect(open?.probability).toBeCloseTo(closed?.probability ?? -1);
  });

  it("does not put the blend tag on the slip seed or an older saved slip", () => {
    const pick = pickWith("ineligible: no recorded edge vs line");
    const model = buildOurRead({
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
    });
    expect(model.other).not.toHaveProperty("source");
    expect(model.other?.combined_probability).toBeCloseTo(1 - 0.724);
    const saved = JSON.parse(JSON.stringify(model.other)) as { source?: string; combined_probability?: number };
    expect(saved.source).toBeUndefined();
    expect(JSON.stringify(saved)).not.toContain("blend");

    const olderSlip = JSON.parse(
      JSON.stringify([
        {
          id: "Bam Adebayo-points",
          player_name: "Bam Adebayo",
          probability: 0.51,
          combined_probability: null,
          direction: "over",
          metric: "points",
        },
      ]),
    ) as Array<{ source?: string; probability: number; combined_probability: number | null }>;
    expect(olderSlip[0]?.source).toBeUndefined();
    expect(olderSlip[0]?.probability).toBe(0.51);
    expect(olderSlip[0]?.combined_probability).toBeNull();
  });
});
