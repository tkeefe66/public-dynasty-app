import { describe, expect, it } from "vitest";
import { leagueStatus, refreshErrorMessage, YAHOO_RECONNECT } from "@/lib/league-status";

describe("league status", () => {
  it("names an automatic retry instead of calling it a fresh queue entry", () => {
    expect(leagueStatus({ warm: true, refresh_job: { id: "j", state: "queued", reason: "execution_failed" } }))
      .toBe("Retrying");
  });

  it("sends a refused Yahoo credential to the reconnect action", () => {
    expect(leagueStatus({ warm: true, refresh_job: { id: "j", state: "needs_attention", reason: YAHOO_RECONNECT } }))
      .toBe("Reconnect Yahoo");
    expect(refreshErrorMessage(YAHOO_RECONNECT, "needs_attention")).toMatch(/Reconnect Yahoo/);
  });
});
