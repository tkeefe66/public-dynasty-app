import { expect, it } from "vitest";
import { leagueStatus } from "../lib/league-status";

it("labels queued Yahoo cooldown as automatic retry", () => {
  // Mutation: generic queued label hides that Yahoo has paused the sync.
  expect(leagueStatus({ warm: false, refresh_job: {
    id: "job", state: "queued", reason: "yahoo_rate_limited",
  } })).toBe("Yahoo cooldown · auto-retry");
});

it("says Reconnect ahead of any other status when the Yahoo sign-in is lost", () => {
  // Mutation: a warm league reads Ready while nothing new can arrive.
  expect(leagueStatus({ warm: true, needs_reconnect: true, refresh_job: null })).toBe("Reconnect");
  expect(leagueStatus({ warm: true, needs_reconnect: false, refresh_job: null })).toBe("Ready");
});
