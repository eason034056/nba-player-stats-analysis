/**
 * SPO-170 follow-up checks. Hit rate and the blend are different numbers
 * so a mix-up cannot hide.
 */
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { OurRead } from "@/components/event/OurRead";
import { PickContextMenu } from "@/components/PickContextMenu";
import { DailyPicksBoard, type DailyPicksBoardProps } from "@/components/picks/DailyPicksBoard";
import { buildOurRead, nbaOtherSideProbability } from "@/lib/event-page";
import {
  MODEL_INELIGIBLE_COPY,
  modelGateStatus,
  modelIneligibleCopy,
} from "@/lib/model-gate";
import { buildPickRows } from "@/lib/picks-board";
import { dailyPickSchema, propReadSchema, type DailyPick } from "@/lib/schemas";
import { todayReads } from "@/lib/today-board";
import { renderWithProviders } from "@/test/test-utils";

const MESSAGE = MODEL_INELIGIBLE_COPY;
const CLOSED = "ineligible: no recorded edge vs line";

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
  tier: "Strong play",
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

function exact(text: string) {
  return (_content: string, element: Element | null) => element?.textContent === text;
}

vi.mock("next/navigation", () => ({
  usePathname: () => "/picks",
  useRouter: () => ({ push: vi.fn() }),
}));

describe("Today featured read", () => {
  it("shows the sentence and Combined for an ineligible daily pick", () => {
    const [card] = todayReads([pickWith(CLOSED)], "nba", "2026-11-10");
    expect(card?.modelNote).toBe(MESSAGE);
    expect(card?.rateLabel).toBe("Combined");
    expect(card?.probabilityText).toBe("72%");
    expect(card?.tier?.label).toBe("Strong play");
    expect(card?.probabilityText).not.toBe("51%");
  });

  it("stays quiet for an eligible pick and for a pick with no gate", () => {
    const [open] = todayReads([pickWith("eligible")], "nba", "2026-11-10");
    expect(open?.modelNote).toBeNull();
    expect(open?.rateLabel).toBeNull();
    expect(open?.probabilityText).toBe("72%");
    const [older] = todayReads([pickWith()], "nba", "2026-11-10");
    expect(older?.modelNote).toBeNull();
    expect(older?.rateLabel).toBeNull();
  });
});

describe("bar label and other-side source", () => {
  it("says Combined when the gate is closed and Model when it is eligible or missing", () => {
    expect(ourRead(pickWith(CLOSED)).bar?.sourceLabel).toBe("Combined");
    expect(ourRead(pickWith("eligible")).bar?.sourceLabel).toBe("Model");
    expect(ourRead(pickWith()).bar?.sourceLabel).toBe("Model");
    expect(buildPickRows([pickWith("eligible")], "nba", "2026-11-10")[0]?.rateLabel).toBeNull();
    expect(buildPickRows([pickWith()], "nba", "2026-11-10")[0]?.rateLabel).toBeNull();
  });

  it("saves the other side as blend when the gate is closed, and model when it is not", () => {
    const gated = nbaOtherSideProbability(0.724, 0.4, CLOSED);
    expect(gated?.source).toBe("blend");
    expect(gated?.probability).toBeCloseTo(1 - 0.724);
    expect(nbaOtherSideProbability(0.724, 0.4, "eligible")?.source).toBe("model");
    expect(nbaOtherSideProbability(0.724, 0.4)?.source).toBe("model");

    const saved = ourRead(pickWith(CLOSED));
    expect(saved.other?.probability).toBeCloseTo(1 - 0.724);
    expect(saved.other?.combined_probability).toBeCloseTo(1 - 0.724);
    expect(saved.other?.probability).not.toBeCloseTo(1 - 0.51);
  });
});

describe("non-string model_gate", () => {
  it("keeps the pick and treats the field as closed", () => {
    const parsed = dailyPickSchema.safeParse({ ...rawPick, model_gate: { reason: "ineligible: unknown market" } });
    expect(parsed.success).toBe(true);
    if (!parsed.success) return;
    expect(typeof parsed.data.model_gate).toBe("string");
    expect(parsed.data.model_gate).not.toBeUndefined();
    expect(modelGateStatus(parsed.data.model_gate)).toBe("ineligible");
    expect(modelIneligibleCopy(parsed.data.model_gate)).toBe(MESSAGE);
  });

  it("keeps a prop read when model_gate is a number", () => {
    const parsed = propReadSchema.safeParse({
      player: "Bam Adebayo",
      market: "player_points",
      line: 18.5,
      side: "over",
      combined_probability: 0.724,
      tier: "Strong play",
      model_gate: 0,
    });
    expect(parsed.success).toBe(true);
    if (!parsed.success) return;
    expect(modelGateStatus(parsed.data.model_gate)).toBe("ineligible");
  });
});

describe("visible label", () => {
  it("prints Combined on the game page, the picks card, and the context menu", async () => {
    const user = userEvent.setup();
    const pick = pickWith(CLOSED);
    const model = ourRead(pick);
    renderWithProviders(
      <OurRead
        model={model}
        isLoading={false}
        isError={false}
        errorText={null}
        primaryInSlip={false}
        otherInSlip={false}
        onAddPrimary={() => {}}
        onAddOther={() => {}}
        onAsk={() => {}}
      />,
    );
    expect(screen.getByText(exact("Combined"))).toBeInTheDocument();
    expect(screen.queryByText(exact("Model"))).not.toBeInTheDocument();
    expect(screen.getByText("Strong play")).toBeInTheDocument();

    const props: DailyPicksBoardProps = {
      league: "nba",
      selectedDate: "2026-11-10",
      onDateChange: vi.fn(),
      analyzedAt: "2026-11-10T18:00:00Z",
      isStale: false,
      picks: [pick],
      isLoading: false,
      isError: false,
      errorMessage: null,
      onRetry: vi.fn(),
      onReanalyze: vi.fn(),
      isReanalyzing: false,
      emptyMessage: null,
      minProbability: 0.65,
      teams: [],
      selectedTeams: new Set(),
      onToggleTeam: vi.fn(),
      onClearTeams: vi.fn(),
      teamFilterEmpty: false,
      showLineup: false,
      isLineupLoading: false,
      isLineupError: false,
      slipDirection: () => null,
      onToggleSlip: vi.fn(),
    };
    renderWithProviders(<DailyPicksBoard {...props} />);
    expect(screen.getAllByText(exact("Combined")).length).toBeGreaterThan(0);
    expect(screen.queryByText(exact("Model"))).not.toBeInTheDocument();

    renderWithProviders(
      <PickContextMenu pick={pick}>
        <button type="button">Open menu</button>
      </PickContextMenu>,
    );
    await user.pointer([{ keys: "[MouseRight]", target: screen.getByRole("button", { name: /open menu/i }) }]);
    expect(screen.getAllByText(exact("Combined")).length).toBeGreaterThan(1);
    expect(screen.queryByText(exact("Model"))).not.toBeInTheDocument();
  });
});
