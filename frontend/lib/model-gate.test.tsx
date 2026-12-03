import type { ReactNode } from "react";
import { screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { OurRead } from "@/components/event/OurRead";
import { DailyPicksBoard, type DailyPicksBoardProps } from "@/components/picks/DailyPicksBoard";
import { TodayBoard } from "@/components/TodayBoard";
import { buildOurRead } from "@/lib/event-page";
import {
  dailyPickSchema,
  dailyPicksResponseSchema,
  eventReadsResponseSchema,
  eventsResponseSchema,
  propReadSchema,
  topReadSchema,
  type DailyPick,
  type PropRead,
} from "@/lib/schemas";
import { renderWithProviders } from "@/test/test-utils";
import nbaPicksFixture from "@/test/fixtures/picks/nba-daily-picks.json";
import { giannisTopRead } from "@/test/fixtures/today/top-read";

const MESSAGE =
  "The model for this market hasn't beaten the line yet, so no model-based pick.";
const NO_EDGE = "ineligible: no recorded edge vs line";
const UNKNOWN_MARKET = "ineligible: unknown market";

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
  probability: 0.724,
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

const heat = {
  event_id: "evt-mia-bos",
  sport_key: "basketball_nba",
  home_team: "Miami Heat",
  away_team: "Boston Celtics",
  commence_time: "2026-11-11T00:30:00Z",
};

function pickWith(modelGate?: string | null): DailyPick {
  if (modelGate === undefined) return dailyPickSchema.parse(rawPick);
  return dailyPickSchema.parse({ ...rawPick, model_gate: modelGate });
}

function renderBoard(picks: DailyPick[]) {
  const props: DailyPicksBoardProps = {
    league: "nba",
    selectedDate: "2026-11-10",
    onDateChange: vi.fn(),
    analyzedAt: "2026-11-10T18:00:00Z",
    isStale: false,
    picks,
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
  return renderWithProviders(<DailyPicksBoard {...props} />);
}

function renderRead(pick: DailyPick | null, read?: PropRead | null) {
  const model = buildOurRead({
    player: pick?.player_name ?? read?.player ?? "Bam Adebayo",
    marketName: "Points",
    market: "player_points",
    binary: false,
    eventId: pick?.event_id ?? "evt-mia-bos",
    homeTeam: pick?.home_team ?? "Miami Heat",
    awayTeam: pick?.away_team ?? "Boston Celtics",
    commenceTime: pick?.commence_time ?? "2026-11-11T00:30:00Z",
    team: pick?.player_team_code ?? "MIA",
    position: null,
    line: pick?.threshold ?? read?.line ?? 18.5,
    pick,
    consensus: null,
    last10: [],
    history: null,
    league: "nba",
    read: read ?? null,
  });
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
  return screen.getByTestId("our-read");
}

const apiMocks = vi.hoisted(() => ({
  getEvents: vi.fn(),
  getDailyPicks: vi.fn(),
}));

vi.mock("next/link", () => ({
  default: ({ href, children, ...props }: { href: string; children: ReactNode }) => (
    <a href={href} {...props}>
      {children}
    </a>
  ),
}));

vi.mock("next/navigation", () => ({
  usePathname: () => "/",
  useRouter: () => ({ push: vi.fn() }),
}));

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, ...apiMocks };
});

describe("model_gate on the parsed payload", () => {
  it("keeps the reason on a daily pick, an event read, and a top read", () => {
    expect(pickWith(NO_EDGE).model_gate).toBe(NO_EDGE);
    const read = propReadSchema.parse({
      player: "Bam Adebayo",
      market: "player_points",
      line: 18.5,
      side: "over",
      combined_probability: 0.62,
      tier: "Playable",
      model_gate: UNKNOWN_MARKET,
    });
    expect(read.model_gate).toBe(UNKNOWN_MARKET);
    const top = topReadSchema.parse({ ...giannisTopRead, model_gate: NO_EDGE });
    expect(top.model_gate).toBe(NO_EDGE);

    const events = eventsResponseSchema.parse({
      date: "2026-11-10",
      events: [{ ...heat, top_read: { ...giannisTopRead, model_gate: NO_EDGE } }],
    });
    expect(events.events[0]?.top_read?.model_gate).toBe(NO_EDGE);
    const reads = eventReadsResponseSchema.parse({
      event_id: "evt-mia-bos",
      source: "snapshot",
      reads: [read],
    });
    expect(reads.reads[0]?.model_gate).toBe(UNKNOWN_MARKET);
  });

  it("parses an older payload that omits model_gate, and a null gate stays absent", () => {
    const olderPick = dailyPickSchema.parse(nbaPicksFixture.picks[0]);
    const olderRead = propReadSchema.parse({
      player: "Bam Adebayo",
      market: "player_points",
      line: 18.5,
      side: "over",
    });
    const olderTop = topReadSchema.parse(giannisTopRead);
    expect(olderPick.model_gate).toBeUndefined();
    expect(olderRead.model_gate).toBeUndefined();
    expect(olderTop.model_gate).toBeUndefined();
    expect(pickWith(null).model_gate).toBeUndefined();
  });
});

describe("picks board model gate", () => {
  it("does not show the ineligible sentence for an older card, and keeps the stored projection", () => {
    const older = dailyPicksResponseSchema.parse(nbaPicksFixture);
    renderBoard(older.picks);
    expect(screen.queryByText(MESSAGE)).not.toBeInTheDocument();
    expect(screen.getByText("Proj 20.4")).toBeInTheDocument();
    expect(screen.getByText("Bam Adebayo")).toBeInTheDocument();
  });

  it("shows the sentence for a closed market and keeps the historical percent and sample", () => {
    renderBoard([pickWith(NO_EDGE)]);
    expect(screen.getByText(MESSAGE)).toBeInTheDocument();
    expect(screen.queryByText(NO_EDGE)).not.toBeInTheDocument();
    expect(screen.getByText("72%")).toBeInTheDocument();
    expect(screen.getByText("22 games")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add to Bet Slip" })).toBeInTheDocument();
  });

  it("uses the same sentence for another ineligible reason", () => {
    renderBoard([pickWith(UNKNOWN_MARKET)]);
    expect(screen.getByText(MESSAGE)).toBeInTheDocument();
    expect(screen.queryByText(UNKNOWN_MARKET)).not.toBeInTheDocument();
    expect(screen.getByText("72%")).toBeInTheDocument();
  });

  it("stays quiet when the market is eligible, even with no projection", () => {
    renderBoard([pickWith("eligible")]);
    expect(screen.queryByText(MESSAGE)).not.toBeInTheDocument();
    expect(screen.getByText("72%")).toBeInTheDocument();
    expect(screen.getByText("22 games")).toBeInTheDocument();
    expect(screen.queryByText(/Proj/)).not.toBeInTheDocument();
  });

  it("keeps the Out treatment and does not add the edge sentence", () => {
    const out = dailyPickSchema.parse({
      ...rawPick,
      injury_status: "Out",
      tier: null,
      combined_probability: null,
      model_gate: NO_EDGE,
    });
    expect(out.model_gate).toBe(NO_EDGE);
    renderBoard([out]);
    expect(screen.queryByText(MESSAGE)).not.toBeInTheDocument();
    expect(screen.queryByText(NO_EDGE)).not.toBeInTheDocument();
    expect(screen.getByText("Bam Adebayo")).toBeInTheDocument();
    expect(screen.getByText("Out")).toBeInTheDocument();
    expect(screen.queryByTestId("pick-rate")).not.toBeInTheDocument();
  });
});

describe("event read model gate", () => {
  it("shows the sentence beside the historical hit rate", () => {
    const read = renderRead(pickWith(NO_EDGE));
    expect(read).toHaveTextContent(MESSAGE);
    expect(read).toHaveTextContent("Historical hit rate 72% over 22 games.");
    expect(read).not.toHaveTextContent(NO_EDGE);
    expect(screen.getByRole("button", { name: /Under instead \(27%\)/ })).toBeInTheDocument();
  });

  it("stays quiet when the pick is eligible and the projection is empty", () => {
    const read = renderRead(pickWith("eligible"));
    expect(read).not.toHaveTextContent(MESSAGE);
    expect(read).toHaveTextContent("Historical hit rate 72% over 22 games.");
  });

  it("stays quiet when an older pick has no gate", () => {
    const read = renderRead(pickWith());
    expect(read).not.toHaveTextContent(MESSAGE);
    expect(read).toHaveTextContent("Historical hit rate 72% over 22 games.");
  });

  it("shows the same sentence for a read-only ineligible reason and keeps the combined percent", () => {
    const posted = propReadSchema.parse({
      player: "Bam Adebayo",
      market: "player_points",
      line: 18.5,
      side: "over",
      combined_probability: 0.62,
      tier: "Playable",
      model_gate: "ineligible: eligibility record missing",
    });
    const read = renderRead(null, posted);
    expect(read).toHaveTextContent(MESSAGE);
    expect(read).toHaveTextContent("Combined probability 62%.");
    expect(read).not.toHaveTextContent("ineligible: eligibility record missing");
  });

  it("keeps Listed Out and does not add the edge sentence", () => {
    const out = dailyPickSchema.parse({
      ...rawPick,
      injury_status: "Out",
      tier: null,
      combined_probability: null,
      model_gate: NO_EDGE,
    });
    const read = renderRead(out);
    expect(read).toHaveTextContent("Listed Out. No model read.");
    expect(read).not.toHaveTextContent(MESSAGE);
    expect(screen.queryByRole("button", { name: /slip/i })).not.toBeInTheDocument();
  });

  it("does not invent an other-side percent when the closed market has no model probability", () => {
    const closed = dailyPickSchema.parse({
      ...rawPick,
      tier: null,
      combined_probability: null,
      model_gate: NO_EDGE,
    });
    const read = renderRead(closed);
    expect(read).toHaveTextContent(MESSAGE);
    expect(read).toHaveTextContent("Historical hit rate 72% over 22 games.");
    expect(screen.queryByRole("button", { name: /instead/i })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Add Over 18.5/ })).toBeInTheDocument();
  });
});

describe("events list top read model gate", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-11-10T18:00:00-06:00"));
    apiMocks.getEvents.mockReset();
    apiMocks.getDailyPicks.mockReset();
    apiMocks.getDailyPicks.mockResolvedValue(
      dailyPicksResponseSchema.parse({
        date: "2026-11-10",
        analyzed_at: "2026-11-10T18:00:00Z",
        total_picks: 0,
        picks: [],
      }),
    );
  });

  async function renderTop(modelGate?: string) {
    const top =
      modelGate === undefined
        ? giannisTopRead
        : { ...giannisTopRead, model_gate: modelGate };
    apiMocks.getEvents.mockResolvedValue(
      eventsResponseSchema.parse({
        date: "2026-11-10",
        events: [{ ...heat, top_read: top }],
      }),
    );
    renderWithProviders(<TodayBoard />);
    return screen.findByTestId("today-web");
  }

  it("shows the sentence on an ineligible top read and keeps the player line", async () => {
    const web = await renderTop("ineligible: eligibility record unreadable");
    expect(within(web).getByText(MESSAGE)).toBeInTheDocument();
    expect(within(web).getByText("Antetokounmpo Under 31.5 PTS")).toBeInTheDocument();
    expect(within(web).queryByText(/ineligible:/)).not.toBeInTheDocument();
    expect(screen.getByTestId("today-mobile")).toHaveTextContent(MESSAGE);
  });

  it("stays quiet when the top read is eligible", async () => {
    const web = await renderTop("eligible");
    expect(within(web).queryByText(MESSAGE)).not.toBeInTheDocument();
    expect(within(web).getByText("Antetokounmpo Under 31.5 PTS")).toBeInTheDocument();
  });

  it("stays quiet when an older top read omits the gate", async () => {
    const web = await renderTop();
    expect(within(web).queryByText(MESSAGE)).not.toBeInTheDocument();
    expect(within(web).getByText("Antetokounmpo Under 31.5 PTS")).toBeInTheDocument();
  });
});
