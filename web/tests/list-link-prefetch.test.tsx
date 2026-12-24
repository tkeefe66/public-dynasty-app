import { describe, expect, it, vi } from "vitest";
import { render } from "@testing-library/react";
import { StandingsTable } from "../components/StandingsTable";
import { TradeCard } from "../components/TradeCard";
import type { LatestTrade, StandingRow } from "../lib/types";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }), useSearchParams: () => new URLSearchParams(),
}));
vi.mock("next/link", () => ({
  default: ({ prefetch, children, ...rest }: { prefetch?: boolean; children: React.ReactNode }) =>
    <a data-prefetch={String(prefetch)} {...rest}>{children}</a>,
}));

const owner = (n: string) => ({ user_id: n, owner_name: n });

describe("rows that open an owner or trade page", () => {
  // Mutation: let the browser prepare every row in view. Each owner or trade
  // page reads the whole saved league, so one dashboard view queued eight reads
  // of a 20 MB file on the one API process.
  it("wait for the click", () => {
    const row = { rank: 1, user_id: "u1", owner: owner("u1"), net_ktc: 0, trades: 0, grade: "C",
      production_total: 0, production_regular: 0, production_playoff: 0, production_toilet: 0 } as unknown as StandingRow;
    const trade: LatestTrade = { trade_id: "t1", date: "2026-09-10", week: 1,
      parties: [owner("a"), owner("b")], assets_short: "", swing_ktc: 0, swing_prod: 0 };
    const { container } = render(<>
      <StandingsTable leagueId="L1" rows={[row]} year="all" currentSeason={2026} />
      <TradeCard leagueId="L1" trade={trade} />
    </>);
    const owners = container.querySelectorAll('a[data-prefetch][href*="/owner/"]');
    const trades = container.querySelectorAll('a[data-prefetch][href*="/trade/"]');
    expect(owners.length).toBeGreaterThan(0);
    expect(trades.length).toBeGreaterThan(0);
    for (const a of [...owners, ...trades]) expect(a.getAttribute("data-prefetch")).toBe("false");
  });
});
