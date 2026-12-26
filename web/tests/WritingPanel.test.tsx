import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { WritingPanel } from "@/components/admin/WritingPanel";
import { setBudget, setWriting, tryAgain, writingStatus, type WritingStatus } from "@/lib/api";

vi.mock("@/components/LlmCostPanel", () => ({ LlmCostPanel: () => <p>Cost breakdown</p> }));
vi.mock("@/lib/api", () => ({ writingStatus: vi.fn(), setWriting: vi.fn(), tryAgain: vi.fn(), setBudget: vi.fn() }));

const budget = { monthly_budget_usd: 50, month_to_date_usd: 12.5, budget_remaining_usd: 37.5 };
const base: WritingStatus = { writing_on: true, server_paused: false, working: 0, waiting_for_limit: 0,
  service_retry_at: 0, failed: [], reconnect: [], checked_at: 0 };
const failed = { id: "job-1", league_id: "synthetic", league_name: "Synthetic League", feature: "analyst",
  about: "Week 4, 2026", cause: "The text did not pass its fact check after every try.", since: 1_790_000_000, automatic: false };

beforeEach(() => { vi.clearAllMocks(); vi.mocked(writingStatus).mockResolvedValue(base); });
afterEach(cleanup);

it("says nothing is needed, and shows spend against the one limit", async () => {
  // Mutation: invent a task, or bring back a second limit.
  render(<WritingPanel budget={budget} />);
  expect(await screen.findByRole("heading", { name: "Writing is on" })).toBeVisible();
  expect(screen.getByText(/Nothing needs you/)).toBeVisible();
  expect(screen.getByText("$12.50")).toBeVisible();
  expect(screen.getAllByRole("spinbutton")).toHaveLength(1);
  vi.mocked(setBudget).mockResolvedValue({ ...budget, monthly_budget_usd: 60 });
  fireEvent.change(screen.getByLabelText("Monthly limit in dollars"), { target: { value: "60" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(setBudget).toHaveBeenCalledWith(60));
});

it("switches writing off and back on with one button and no reason to type", async () => {
  render(<WritingPanel budget={budget} />);
  vi.mocked(writingStatus).mockResolvedValue({ ...base, writing_on: false });
  fireEvent.click(await screen.findByRole("button", { name: "Turn writing off" }));
  expect(await screen.findByRole("heading", { name: "Writing is off" })).toBeVisible();
  expect(setWriting).toHaveBeenLastCalledWith(false);
  fireEvent.click(screen.getByRole("button", { name: "Turn writing on" }));
  await waitFor(() => expect(setWriting).toHaveBeenLastCalledWith(true));
});

it("never asks the owner to act on something the app is still retrying", async () => {
  // Mutation: put a button beside work that needs nobody.
  vi.mocked(writingStatus).mockResolvedValue({ ...base, failed: [{ ...failed, automatic: true }] });
  render(<WritingPanel budget={budget} />);
  expect(await screen.findByText(/Nothing needs you/)).toBeVisible();
  expect(screen.queryByRole("button", { name: /Try again/ })).not.toBeInTheDocument();
  expect(screen.getByText("1 piece is being written again")).toBeVisible();
  expect(screen.getByText("Weekly recap: Week 4, 2026")).toBeInTheDocument();
});

it("offers a button only for work held by a restore, and drops it once taken", async () => {
  vi.mocked(writingStatus).mockResolvedValueOnce({ ...base, failed: [failed] });
  render(<WritingPanel budget={budget} />);
  expect(await screen.findByText("Weekly recap: Week 4, 2026")).toBeVisible();
  expect(screen.getByText(/Synthetic League/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: /Try again/ }));
  await waitFor(() => expect(tryAgain).toHaveBeenCalledWith("job-1"));
  expect(await screen.findByText(/Nothing needs you/)).toBeVisible();
});

it("keeps the item and says why when a try is refused", async () => {
  // Mutation: clear the row before the server accepted it.
  vi.mocked(writingStatus).mockResolvedValue({ ...base, failed: [failed] });
  vi.mocked(tryAgain).mockRejectedValue(new Error("This has already moved on."));
  render(<WritingPanel budget={budget} />);
  fireEvent.click(await screen.findByRole("button", { name: /Try again/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent("This has already moved on.");
  expect(screen.getByText("Weekly recap: Week 4, 2026")).toBeVisible();
});

it("names the league and the person whose Yahoo sign-in lapsed", async () => {
  vi.mocked(writingStatus).mockResolvedValue({ ...base, reconnect: [
    { league_id: "1.l.2", name: "Yahoo League", members: [{ name: "Sample", reason: "refused" }] }] });
  render(<WritingPanel budget={budget} />);
  expect(await screen.findByText("Yahoo League")).toBeVisible();
  expect(screen.getByText(/needed from Sample/)).toBeVisible();
  expect(screen.getByRole("link", { name: "Reconnect Yahoo" })).toHaveAttribute("href", "/leagues/add");
});

it("offers no switch when a server setting holds writing back", async () => {
  // Mutation: show a button that cannot work.
  vi.mocked(writingStatus).mockResolvedValue({ ...base, writing_on: false, server_paused: true });
  render(<WritingPanel budget={null} />);
  expect(await screen.findByText(/server setting/)).toBeVisible();
  expect(screen.queryByRole("button", { name: /Turn writing/ })).not.toBeInTheDocument();
  expect(screen.getByText(/Spending didn't load/)).toBeVisible();
});
