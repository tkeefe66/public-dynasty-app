import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { AnalystArchive } from "@/components/AnalystArchive";
import { HeadlineMoves } from "@/components/HeadlineMoves";
import type { DashboardResp } from "@/lib/types";

const editions = [
  { season: 2026, week: 2, league_name: "Test League", generated_at: "2026-09-22T12:00:00Z", markdown: "## Heroes\n**Alice** won again.", model: "test" },
  { season: 2026, week: 1, league_name: "Test League", generated_at: "2026-09-15T12:00:00Z", markdown: "## Opening week\nBob wins.", model: "test" },
];

describe("The Analyst", () => {
  it("keeps results packets out of the reader archive", () => {
    // Mutation: expose private results as a published Analyst edition.
    render(<AnalystArchive leagueId="123" editions={[{ ...editions[0], edition_type: "results" }]} />);
    expect(screen.getByText("The first edition is on its way.")).toBeInTheDocument();
    expect(screen.queryByText("Alice")).not.toBeInTheDocument();
    expect(screen.queryByText(/AI-written from league results/)).not.toBeInTheDocument();
  });
  it("hides correction notes and preserves readable original text", () => {
    render(<AnalystArchive leagueId="123" editions={[{
      ...editions[0], revision: 2, correction_note: "Corrected ownership.", original_markdown: "Original draft.",
    }]} />);
    expect(screen.queryByText("Corrected ownership.")).not.toBeInTheDocument();
    expect(screen.getByText("View original edition")).toBeInTheDocument();
    expect(screen.getByText("Original draft.")).toBeInTheDocument();
  });
  it("links the homepage recap to its own league archive", () => {
    // Mutation: omit the link or send it to another league.
    render(<HeadlineMoves data={{ phase: "regular", phase_week: 1 } as DashboardResp} leagueId="123" />);
    expect(screen.getByRole("link", { name: /Browse weekly recaps/ })).toHaveAttribute("href", "/league/123/analyst");
  });
  it("opens a saved edition and provides permanent week links", () => {
    // Mutation: ignore the selected edition and always render newest.
    render(<AnalystArchive leagueId="123" editions={editions} selected="2026-1" />);
    expect(screen.getByRole("heading", { name: "Opening week" })).toBeInTheDocument();
    expect(screen.getByText(/AI-written from league results/)).toBeInTheDocument();
    expect(screen.queryByText("Alice")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "2026 · Week 2" })).toHaveAttribute("href", "/league/123/analyst?edition=2026-2");
  });
  it("shows a waiting state before the first saved edition", () => {
    // Mutation: present invented recap content when the archive is empty.
    render(<AnalystArchive leagueId="123" editions={[]} />);
    expect(screen.getByText("The first edition is on its way.")).toBeInTheDocument();
  });
  it("does not execute markup in generated text", () => {
    // Mutation: render untrusted model output as raw HTML.
    const { container } = render(<AnalystArchive leagueId="123" editions={[{ ...editions[0], markdown: '<script>alert(1)</script>\n\n## Heroes\n**Alice** wins.' }]} />);
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("strong")?.textContent).toBe("Alice");
  });
  it("names a two-week playoff round by both of its weeks", () => {
    // Mutation: label a two-week final by its last week alone.
    render(<AnalystArchive leagueId="123" editions={[{ ...editions[0], week: 17, nfl_weeks: [16, 17], playoff_round: 3 }]} />);
    expect(screen.getByRole("heading", { name: "Weeks 16–17 · 2026" })).toBeInTheDocument();
    expect(screen.getByText("Test League · Playoff round 3")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "2026 · Weeks 16–17" })).toHaveAttribute("href", "/league/123/analyst?edition=2026-17");
  });
  const pending = [{ season: 2026, week: 3, nfl_weeks: [3], status: "settling", message: "Scores are settling." }];
  it("says why the newest week has no recap above the last readable one", () => {
    // Mutation: show week 2 as the latest with no word about week 3.
    render(<AnalystArchive leagueId="123" editions={editions} pending={pending} />);
    expect(screen.getByRole("status")).toHaveTextContent("No recap yet for Week 3. Scores are settling.");
    expect(screen.getByRole("heading", { name: "Heroes" })).toBeInTheDocument();
    expect(screen.getAllByRole("link", { name: /2026 · Week/ })[0]).toHaveTextContent("Week 3 · no recap yet");
  });
  it("opens a held week to its reason, not another week or a generic wait", () => {
    // Mutation: ignore the pending list when a held week is selected.
    render(<AnalystArchive leagueId="123" editions={editions} pending={pending} selected="2026-3" />);
    expect(screen.getByRole("heading", { name: "No recap yet for Week 3." })).toBeInTheDocument();
    expect(screen.getByText("Scores are settling.")).toBeInTheDocument();
    expect(screen.queryByText("Alice")).not.toBeInTheDocument();
  });
});
