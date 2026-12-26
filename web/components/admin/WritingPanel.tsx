"use client";

import { useCallback, useEffect, useState } from "react";
import { BudgetEditor } from "@/components/BudgetEditor";
import { LlmCostPanel } from "@/components/LlmCostPanel";
import { Button } from "@/components/furniture/Button";
import { IndeterminateBar } from "@/components/furniture/IndeterminateBar";
import { Panel } from "@/components/furniture/Panel";
import { Row } from "@/components/furniture/Row";
import { Section, SectionTitle } from "@/components/furniture/Section";
import { StateMessage } from "@/components/furniture/StateMessage";
import { setWriting, tryAgain, writingStatus, type BudgetStatus, type WritingStatus } from "@/lib/api";

const FEATURES: Record<string, string> = {
  trade_story: "Trade story",
  gm_rating_blurb: "GM profile",
  franchise_blurb: "Franchise outlook",
  analyst: "Weekly recap",
  recap_video: "Weekly video",
  refresh: "League data refresh",
  analyst_refresh: "Weekly results",
};
const POLL_MS = 60_000;

const quiet =
  "inline-flex min-h-tap flex-none items-center rounded-sm border border-rule-strong px-4 text-figure font-semibold text-ink hover:bg-surface-sunk disabled:cursor-not-allowed disabled:text-dim";

const clock = (seconds: number) =>
  new Date(seconds * 1000).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });
const day = (seconds: number) =>
  new Date(seconds * 1000).toLocaleDateString("en-US", { month: "short", day: "numeric" });
const count = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

function summary(status: WritingStatus): string {
  if (status.server_paused) return "A server setting is holding writing back, so it can't be switched on here.";
  if (!status.writing_on) return "Nothing new is written. Everything already published stays up.";
  const parts = [];
  if (status.service_retry_at) parts.push(`The writing service isn't answering. The app asks again at ${clock(status.service_retry_at)}.`);
  if (status.waiting_for_limit) parts.push(`${count(status.waiting_for_limit, "piece is", "pieces are")} waiting for room in the monthly limit.`);
  if (status.working) parts.push(`${count(status.working, "job is", "jobs are")} queued or running.`);
  return parts.join(" ") || "Recaps, trade stories and profiles are written by themselves.";
}

/**
 * Everything the owner controls about writing, on one screen: the switch, the
 * one monthly limit, what only a person can fix, and what is still being
 * written again. There is nothing to approve here, on purpose.
 */
export function WritingPanel({ budget }: { budget: BudgetStatus | null }) {
  const [status, setStatus] = useState<WritingStatus | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const [costs, setCosts] = useState(false);

  const load = useCallback(async () => {
    try {
      setStatus(await writingStatus());
      setError("");
    } catch {
      setError("The writing status didn't load. Not you, us.");
    }
  }, []);
  useEffect(() => {
    void load();
    const timer = setInterval(() => void load(), POLL_MS);
    return () => clearInterval(timer);
  }, [load]);

  async function run(key: string, action: () => Promise<unknown>) {
    setBusy(key);
    setError("");
    try {
      await action();
      await load();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "That didn't go through. Try again.");
    } finally {
      setBusy("");
    }
  }

  if (!status) {
    return error
      ? <StateMessage tone="negative" kicker="Status unavailable" headline={error}
          action={<Button className="px-4" onClick={() => void load()}>Reload</Button>} />
      : <IndeterminateBar className="max-w-[220px]" label="Loading writing status" />;
  }
  const blocked = status.failed.filter((item) => !item.automatic);
  const retrying = status.failed.filter((item) => item.automatic);
  const needs = blocked.length + status.reconnect.length;
  return <div>
    <Section>
      <Panel className="flex flex-wrap items-center justify-between gap-4 p-5">
        <div className="min-w-0">
          <h2 className="font-display text-section font-bold tracking-[-0.024em]">
            {status.writing_on ? "Writing is on" : "Writing is off"}
          </h2>
          <p role="status" className="mt-1 max-w-[60ch] text-prose text-body">{summary(status)}</p>
        </div>
        {!status.server_paused && (status.writing_on
          ? <button type="button" className={quiet} disabled={!!busy}
              onClick={() => void run("writing", () => setWriting(false))}>Turn writing off</button>
          : <Button className="flex-none px-4" disabled={!!busy}
              onClick={() => void run("writing", () => setWriting(true))}>Turn writing on</Button>)}
      </Panel>
      {error && <p role="alert" className="mt-3 text-prose text-neg-strong">{error}</p>}
    </Section>

    <Section>
      <SectionTitle title="Needs you" />
      {!needs && <p className="text-prose text-body">Nothing needs you. The app retries problems by itself.</p>}
      {!!needs && <Panel>
        {status.reconnect.map((league) => <Row key={league.league_id} cols="minmax(0,1fr) auto" className="gap-3 py-3 font-sans">
          <div className="min-w-0">
            <p className="text-prose font-semibold text-ink">{league.name || league.league_id}</p>
            <p className="mt-0.5 text-prose text-body">
              Yahoo sign-in needed{league.members.length ? ` from ${league.members.map((m) => m.name).join(" or ")}` : ""}. New weeks can&apos;t load until then.
            </p>
          </div>
          <Button as="link" href="/leagues/add" className="flex-none px-4">Reconnect Yahoo</Button>
        </Row>)}
        {blocked.map((item) => <Row key={item.id} cols="minmax(0,1fr) auto" className="gap-3 py-3 font-sans">
          <div className="min-w-0">
            <p className="text-prose font-semibold text-ink">
              {FEATURES[item.feature] ?? "Writing"}{item.about ? `: ${item.about}` : ""}
            </p>
            <p className="mt-0.5 text-prose text-body">{item.cause}</p>
            <p className="mt-0.5 text-figure text-dim">{item.league_name || item.league_id} · {day(item.since)}</p>
          </div>
          <button type="button" className={quiet} disabled={!!busy}
            aria-label={`Try again: ${FEATURES[item.feature] ?? "Writing"}${item.about ? ` ${item.about}` : ""}`}
            onClick={() => void run(item.id, () => tryAgain(item.id))}>
            {busy === item.id ? "Starting…" : "Try again"}
          </button>
        </Row>)}
      </Panel>}
      {!!retrying.length && <details className="mt-4">
        <summary className="min-h-tap cursor-pointer content-center text-prose font-semibold text-ink">
          {count(retrying.length, "piece is", "pieces are")} being written again
        </summary>
        <Panel className="mt-3">
          {retrying.map((item) => <Row key={item.id} cols="minmax(0,1fr)" className="py-3 font-sans">
            <div className="min-w-0">
              <p className="text-prose font-semibold text-ink">
                {FEATURES[item.feature] ?? "Writing"}{item.about ? `: ${item.about}` : ""}
              </p>
              <p className="mt-0.5 text-prose text-body">{item.cause} The app tries again by itself.</p>
              <p className="mt-0.5 text-figure text-dim">{item.league_name || item.league_id} · {day(item.since)}</p>
            </div>
          </Row>)}
        </Panel>
      </details>}
    </Section>

    {budget
      ? <BudgetEditor initial={budget} />
      : <p className="mb-6 text-prose text-neg-strong">Spending didn&apos;t load. Refresh to try again.</p>}
    <details onToggle={(event) => { if (event.currentTarget.open) setCosts(true); }}>
      <summary className="min-h-tap cursor-pointer content-center text-prose font-semibold text-ink">Where the money went</summary>
      <div className="mt-3">{costs && <LlmCostPanel />}</div>
    </details>
  </div>;
}
