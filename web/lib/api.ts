import {
  BetsSummaryResp, DashboardResp, DashboardYear, DraftBoardResp, DraftSeasonsResp, LatestTrade, LeaderboardResp,
  Lens, OwnerDetailResp, OwnerNameEntry, OwnerNamesResp, OwnerProfile, ProfilesMap,
  SideBetCreateBody, SideBetListResp, SideBetUpdateBody, SideBetView, TradeDetailResp, Year,
} from "./types";
import type { ScoringResp } from "./scoring";
import { refreshErrorMessage } from "./league-status";

const BASE = typeof window === "undefined"
  ? `${process.env.API_URL || "http://localhost:8000"}/api`
  : "/api";

export class ApiError extends Error {
  readonly code?: string;
  constructor(public status: number, message: string, public detail: unknown = message) {
    super(message);
    if (detail && typeof detail === "object" && "code" in detail && typeof detail.code === "string") this.code = detail.code;
  }
}

function apiErrorMessage(detail: unknown, fallback: string): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return detail.map(item => {
    const location = Array.isArray(item?.loc) ? item.loc.join(".") + ": " : "";
    return location + (typeof item?.msg === "string" ? item.msg : fallback);
  }).join("; ") || fallback;
  if (detail && typeof detail === "object" && "message" in detail && typeof detail.message === "string") return detail.message;
  return fallback;
}

// Server-side auth-header provider. Client fetches go through the same-origin
// Route Handler proxy (which swaps the session cookie for a Bearer), so they
// need nothing here. RSC fetches call the backend (API_URL) directly and must
// attach a Bearer themselves — lib/auth-server.ts registers a provider for that
// via this hook. Kept as an injected function so this module stays free of any
// server-only import and is safe to bundle into client components.
type ServerAuthProvider = () => Promise<Record<string, string>>;
let _serverAuth: ServerAuthProvider | null = null;

export function registerServerAuth(provider: ServerAuthProvider): void {
  _serverAuth = provider;
}

async function jsonFetch<T>(url: string, init?: RequestInit): Promise<T> {
  // Default to no-store: this is live league data kept current by the backend's
  // periodic auto-refresh. Next.js 14 fetch() otherwise defaults to force-cache
  // (the Data Cache), which pins SSR responses to the first build and serves
  // stale dashboard/trade/owner data indefinitely. Callers may override via init.
  let headers: Record<string, string> = { ...(init?.headers as Record<string, string>) };
  if (typeof window === "undefined" && _serverAuth) {
    headers = { ...headers, ...(await _serverAuth()) };
  }
  const resp = await fetch(url, { cache: "no-store", ...init, headers });
  if (!resp.ok) {
    const detail = await resp
      .json().then((d) => d.detail).catch(() => resp.statusText);
    throw new ApiError(resp.status, apiErrorMessage(detail, resp.statusText || `Request failed (${resp.status}).`), detail);
  }
  return (await resp.json()) as T;
}

export function dashboard(
  leagueId: string,
  opts: { year?: DashboardYear; lens?: Lens } = {},
): Promise<DashboardResp> {
  const sp = new URLSearchParams();
  if (opts.year !== undefined) sp.set("year", String(opts.year));
  if (opts.lens) sp.set("lens", opts.lens);
  const qs = sp.toString();
  return jsonFetch<DashboardResp>(
    `${BASE}/league/${leagueId}${qs ? `?${qs}` : ""}`,
  );
}

export interface AnalystSource {
  publisher: string;
  title: string;
  published_at?: string | null;
  url?: string | null;
}

export interface AnalystEdition {
  edition_type?: "roast" | "results";
  season: number;
  week: number;
  nfl_weeks?: number[];
  playoff_round?: number | null;
  league_name: string;
  generated_at: string;
  model: string;
  markdown: string;
  revision?: number;
  correction_note?: string | null;
  original_markdown?: string | null;
  sources?: AnalystSource[];
  context_note?: string | null;
}

/** A week the app knows about with no readable recap, and the reason why. */
export interface AnalystPendingWeek {
  season: number;
  week: number;
  nfl_weeks?: number[];
  playoff_round?: number | null;
  status: string;
  message: string;
}

export function analystArchive(leagueId: string): Promise<{ editions: AnalystEdition[]; pending?: AnalystPendingWeek[] }> {
  return jsonFetch(`${BASE}/league/${leagueId}/analyst`);
}

export function analystShareState(leagueId: string, season: number, week: number): Promise<{ token: string | null }> {
  return jsonFetch(`${BASE}/league/${encodeURIComponent(leagueId)}/analyst/${season}/${week}/share`, { signal: AbortSignal.timeout(10000) });
}

export function analystPrivateMedia(leagueId: string, season: number, week: number): Promise<{ media: import("./recap-media").RecapMediaInfo | null; video_status?: import("./recap-media").RecapVideoStatus; revision?: number; markdown?: string }> {
  return jsonFetch(`${BASE}/league/${encodeURIComponent(leagueId)}/analyst/${season}/${week}/media`, { signal: AbortSignal.timeout(10000) });
}

export function scoringLeaders(leagueId: string): Promise<ScoringResp> {
  return jsonFetch(`${BASE}/league/${leagueId}/scoring`);
}

export function tradesList(
  leagueId: string,
  opts: { year?: Year | string; lens?: Lens | string } = {},
): Promise<LatestTrade[]> {
  const sp = new URLSearchParams();
  if (opts.year !== undefined && String(opts.year) !== "all") {
    sp.set("year", String(opts.year));
  }
  if (opts.lens) sp.set("lens", String(opts.lens));
  const qs = sp.toString();
  return jsonFetch<LatestTrade[]>(
    `${BASE}/league/${leagueId}/trades${qs ? `?${qs}` : ""}`,
  );
}

export function leaderboard(
  leagueId: string,
  opts: { year?: Year | string } = {},
): Promise<LeaderboardResp> {
  const sp = new URLSearchParams();
  if (opts.year !== undefined && String(opts.year) !== "all") {
    sp.set("year", String(opts.year));
  }
  const qs = sp.toString();
  return jsonFetch<LeaderboardResp>(
    `${BASE}/league/${leagueId}/leaderboard${qs ? `?${qs}` : ""}`,
  );
}

export function ownerDetail(
  leagueId: string, userId: string,
): Promise<OwnerDetailResp> {
  return jsonFetch<OwnerDetailResp>(
    `${BASE}/league/${leagueId}/owner/${userId}`,
  );
}

export function tradeDetail(
  leagueId: string, tradeId: string,
): Promise<TradeDetailResp> {
  return jsonFetch<TradeDetailResp>(
    `${BASE}/league/${leagueId}/trade/${tradeId}`,
  );
}

/** One draft class, every owner. 409 on a cold cache; 404 (with the seasons
 *  that DO exist named in the detail) when this season has no draft class. */
export function draftBoard(
  leagueId: string, season: number,
): Promise<DraftBoardResp> {
  return jsonFetch<DraftBoardResp>(
    `${BASE}/league/${leagueId}/draft/${season}`,
  );
}

/** Every draft season on this chain, newest first. 409 on a cold cache, same
 *  contract as `draftBoard` — used by the `/draft` redirect route to pick a
 *  season before it can fetch a board. */
export function draftSeasons(leagueId: string): Promise<DraftSeasonsResp> {
  return jsonFetch<DraftSeasonsResp>(
    `${BASE}/league/${leagueId}/draft/seasons`,
  );
}

/** All owner profiles for the league ({} if none saved). Never 409s. */
export function getProfiles(leagueId: string): Promise<ProfilesMap> {
  return jsonFetch<ProfilesMap>(`${BASE}/league/${leagueId}/profiles`);
}

/** Upsert one owner's profile; resolves to the full updated league map. */
export function putProfile(
  leagueId: string, userId: string, profile: OwnerProfile,
): Promise<ProfilesMap> {
  return jsonFetch<ProfilesMap>(
    `${BASE}/league/${leagueId}/profiles/${userId}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(profile),
    },
  );
}

export function getOwnerNames(leagueId: string): Promise<OwnerNamesResp> {
  return jsonFetch<OwnerNamesResp>(`${BASE}/league/${leagueId}/owner-names`);
}

export function putOwnerNames(
  leagueId: string,
  overrides: Record<string, string>,
): Promise<{ ok: boolean }> {
  return jsonFetch<{ ok: boolean }>(`${BASE}/league/${leagueId}/owner-names`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ overrides }),
  });
}

// ── Onboarding / memberships (/api/me/*) ──────────────────────────────────────

export interface MyLeague {
  league_id: string;
  name: string | null;
  season: number | null;
  warm: boolean;
  /** Optional during rolling deploys; missing means no job status is known. */
  refresh_job?: Pick<RefreshJob, "id" | "state" | "reason"> | null;
  /** A Yahoo league this person must sign in to Yahoo again for. */
  needs_reconnect?: boolean;
  sleeper_roster_id: number | null;
  added_at: string;
}

export interface SleeperLeague {
  league_id: string;
  name: string;
  season: number;
  total_rosters: number;
  already_imported: boolean;
  format: "dynasty" | "keeper" | "redraft" | "unverified";
}

/** The current user's imported leagues. */
export function myLeagues(): Promise<MyLeague[]> {
  return jsonFetch<MyLeague[]>(`${BASE}/me/leagues`);
}

export interface MeProfile {
  email: string;
  name: string | null;
  avatar_url: string | null;
  sleeper_user_id: string | null;
  sleeper_username: string | null;
  is_admin: boolean;
}

/** The current user's profile (incl. soft Sleeper link). */
export function getMe(): Promise<MeProfile> {
  return jsonFetch<MeProfile>(`${BASE}/me`);
}

/** Link a Sleeper username to the account (personalization only). */
export function linkSleeper(username: string): Promise<MeProfile> {
  return jsonFetch<MeProfile>(`${BASE}/me/link-sleeper`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username }),
  });
}

/** Clear the Sleeper link. */
export function unlinkSleeper(): Promise<MeProfile> {
  return jsonFetch<MeProfile>(`${BASE}/me/link-sleeper`, { method: "DELETE" });
}

/** Discover a Sleeper user's leagues (dynasty, keeper, or redraft). Omit
 *  username to use the linked account. Defaults to current season. */
export function sleeperLeagues(
  username?: string,
  season?: number,
): Promise<SleeperLeague[]> {
  const sp = new URLSearchParams();
  if (username) sp.set("username", username);
  if (season) sp.set("season", String(season));
  const qs = sp.toString();
  return jsonFetch<SleeperLeague[]>(
    `${BASE}/me/sleeper-leagues${qs ? `?${qs}` : ""}`,
  );
}

export interface YahooStatus {
  configured: boolean;
  status: "connected" | "disconnected" | "reconnect" | "unavailable";
}

export function yahooStatus(): Promise<YahooStatus> {
  return jsonFetch(`${BASE}/me/yahoo/status`);
}

export function yahooLeagues(): Promise<SleeperLeague[]> {
  return jsonFetch(`${BASE}/me/yahoo/leagues`);
}

export function disconnectYahoo(): Promise<{ status: string }> {
  return jsonFetch(`${BASE}/me/yahoo/connection`, { method: "DELETE" });
}

/** Import a league for the current user (idempotent, cap-enforced). */
export function addLeague(
  leagueId: string,
  opts: { name?: string; sleeperRosterId?: number } = {},
): Promise<MyLeague> {
  return jsonFetch<MyLeague>(`${BASE}/me/leagues`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      league_id: leagueId,
      name: opts.name,
      sleeper_roster_id: opts.sleeperRosterId,
    }),
  });
}

/** Drop a membership (204, no body). */
export async function removeLeague(leagueId: string): Promise<void> {
  const headers: Record<string, string> = {};
  if (typeof window === "undefined" && _serverAuth) {
    Object.assign(headers, await _serverAuth());
  }
  const resp = await fetch(`${BASE}/me/leagues/${leagueId}`, {
    method: "DELETE",
    cache: "no-store",
    headers,
  });
  if (!resp.ok) throw new ApiError(resp.status, resp.statusText);
}

// ── App-owner admin (/api/admin/*) ────────────────────────────────────────────

export interface BudgetStatus {
  monthly_budget_usd: number;
  month_to_date_usd: number;
  budget_remaining_usd: number | null;
}

export interface AdminOverview {
  users: number;
  memberships: number;
  leagues: number;
  budget: BudgetStatus;
}

export interface AdminLeague {
  league_id: string;
  name: string | null;
  season: number | null;
  format: string | null;
  member_count: number;
  warm: boolean;
  spend_mtd_usd: number;
  active_users: number;
  last_activity: string | null;
  reconnect?: { members: { name: string; reason: string }[]; waiting_jobs: number } | null;
}

export interface AdminUserLeague {
  league_id: string;
  name: string | null;
}

export interface AdminUser {
  id: string;
  email: string;
  name: string | null;
  is_admin: boolean;
  league_count: number;
  leagues: AdminUserLeague[];
  active_days: number;
  last_active_at: string | null;
  created_at: string;
}

export interface DailyPoint {
  date: string;
  count: number;
}

export interface AdminActiveUsers {
  daily: DailyPoint[];
  d1: number;
  d7: number;
  d30: number;
}

export interface AdminActivityEvent {
  path: string;
  route: string;
  league_id: string | null;
  league_name: string | null;
  created_at: string;
}

export interface AdminUserActivity {
  email: string;
  name: string | null;
  recent: AdminActivityEvent[];
  daily: DailyPoint[];
}

export function adminOverview(): Promise<AdminOverview> {
  return jsonFetch<AdminOverview>(`${BASE}/admin/overview`);
}

export function adminLeagues(): Promise<AdminLeague[]> {
  return jsonFetch<AdminLeague[]>(`${BASE}/admin/leagues`);
}

export function adminUsers(): Promise<AdminUser[]> {
  return jsonFetch<AdminUser[]>(`${BASE}/admin/users`);
}

export function adminActiveUsers(): Promise<AdminActiveUsers> {
  return jsonFetch<AdminActiveUsers>(`${BASE}/admin/telemetry/active-users`);
}

export function adminUserActivity(userId: string): Promise<AdminUserActivity> {
  return jsonFetch<AdminUserActivity>(`${BASE}/admin/users/${userId}/activity`);
}

export interface AdminBackupStatus {
  enabled: boolean;
  last_ok_at: string | null;
  last_error: string | null;
  last_run_id: string | null;
}

export function adminBackups(): Promise<AdminBackupStatus> {
  return jsonFetch<AdminBackupStatus>(`${BASE}/admin/backups`);
}

export interface WritingStatus {
  writing_on: boolean;
  /** A server setting has switched writing off; the page cannot undo it. */
  server_paused: boolean;
  working: number;
  waiting_for_limit: number;
  /** When the writing service is asked again, or 0. Unix seconds. */
  service_retry_at: number;
  failed: { id: string; league_id: string; league_name: string | null; feature: string;
    about: string; cause: string; since: number;
    /** The app keeps trying this by itself; nobody has to do anything. */
    automatic: boolean }[];
  reconnect: { league_id: string; name: string | null; members: { name: string; reason: string }[] }[];
  checked_at: number;
}

function post<T>(path: string, body: unknown): Promise<T> {
  return jsonFetch<T>(`${BASE}/admin/generation${path}`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
}

export function writingStatus(): Promise<WritingStatus> {
  return jsonFetch<WritingStatus>(`${BASE}/admin/generation`);
}

export function setWriting(on: boolean): Promise<WritingStatus> {
  return post<WritingStatus>("/writing", { on });
}

/** Give something the app stopped on one more round of tries. */
export function tryAgain(id: string): Promise<{ id: string; state: string }> {
  return post("/try-again", { id });
}

export function setBudget(monthlyBudgetUsd: number): Promise<BudgetStatus> {
  return jsonFetch<BudgetStatus>(`${BASE}/admin/budget`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ monthly_budget_usd: monthlyBudgetUsd }),
  });
}

export interface RefreshJob {
  id: string;
  state: string;
  reason: string;
  progress: { stage?: string; message?: string; done?: number; total?: number };
}

export interface RefreshEvent {
  stage: string;
  message?: string;
  done?: number;
  total?: number;
  /** A stopped job cannot be retried by resubmitting its saved request. */
  retryable?: boolean;
}

export function refreshStream(
  leagueId: string,
  onEvent: (e: RefreshEvent) => void,
  options: { jobId?: string; idempotencyKey?: string } = {},
): { close: () => void } {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  let closed = false;
  let polls = 0;
  const close = () => {
    closed = true;
    controller.abort();
    if (timer !== undefined) clearTimeout(timer);
  };
  const error = (reason?: string, state?: string) => {
    if (closed) return;
    const message = refreshErrorMessage(reason, state);
    onEvent({ stage: "error", message, ...(state ? { retryable: false } : {}) });
    close();
  };
  const observe = async (job: RefreshJob): Promise<void> => {
    if (closed) return;
    if (job.state === "succeeded") {
      onEvent({ stage: "done" });
      close();
      return;
    }
    if (["held", "needs_attention", "failed", "cancelled", "superseded"].includes(job.state)) {
      error(job.reason, job.state);
      return;
    }
    if (!["queued", "running"].includes(job.state)) {
      error();
      return;
    }
    onEvent({ ...job.progress, stage: job.progress.stage || "queued",
      message: job.progress.message || "Refresh queued. You can leave this page while it runs." });
    const cooling = job.state === "queued" && job.reason === "yahoo_rate_limited";
    if (cooling) polls = 0;
    if (!cooling && ++polls >= 300) {
      onEvent({ stage: "error", message: "Refresh is still running. It will continue in the background; return later to see the updated data." });
      close();
      return;
    }
    timer = setTimeout(() => {
      void jsonFetch<RefreshJob>(
        `${BASE}/league/${encodeURIComponent(leagueId)}/refresh-jobs/${encodeURIComponent(job.id)}`,
        { signal: controller.signal },
      ).then(observe).catch(() => error());
    }, cooling ? 30000 : 2000);
  };
  const path = `${BASE}/league/${encodeURIComponent(leagueId)}/refresh-jobs`;
  // Returning to an existing job is read-only, including failed or paused jobs.
  // Only the first build (or an explicit new attempt) submits work. A stable
  // key lets the caller survive effect restarts without submitting duplicates.
  const request = options.jobId
    ? jsonFetch<RefreshJob>(`${path}/${encodeURIComponent(options.jobId)}`, { signal: controller.signal })
    : jsonFetch<RefreshJob>(path, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ idempotency_key: options.idempotencyKey ?? crypto.randomUUID() }),
      signal: controller.signal,
    });
  void request.then(observe).catch(() => error());
  return { close };
}

// ── Side bets ──────────────────────────────────────────────────────────────

export function listBets(
  leagueId: string,
  opts: { ownerId?: string; season?: number } = {},
): Promise<SideBetListResp> {
  const params = new URLSearchParams();
  if (opts.ownerId) params.set("owner_id", opts.ownerId);
  if (opts.season != null) params.set("season", String(opts.season));
  const qs = params.toString();
  return jsonFetch<SideBetListResp>(
    `${BASE}/league/${leagueId}/bets${qs ? `?${qs}` : ""}`,
  );
}

export function createBet(
  leagueId: string,
  body: SideBetCreateBody,
): Promise<SideBetView> {
  return jsonFetch<SideBetView>(`${BASE}/league/${leagueId}/bets`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function updateBet(
  leagueId: string,
  betId: string,
  body: SideBetUpdateBody,
): Promise<SideBetView> {
  return jsonFetch<SideBetView>(`${BASE}/league/${leagueId}/bets/${betId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function betsSummary(
  leagueId: string,
  season?: number,
): Promise<BetsSummaryResp> {
  const qs = season != null ? `?season=${season}` : "";
  return jsonFetch<BetsSummaryResp>(
    `${BASE}/league/${leagueId}/bets/summary${qs}`,
  );
}
