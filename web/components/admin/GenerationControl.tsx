"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { generationRequest } from "@/lib/api";
import { FEATURE_LABELS, GenerationFeature, GenerationOverview, GenerationPage, GenerationRecord, GenerationSeries } from "@/lib/generation";
import { GenerationRecovery } from './GenerationRecovery';
import { GenerationRecapWorkspace } from './GenerationRecapWorkspace';
import styles from './GenerationStudio.module.css';
import { GenerationSettings } from "./GenerationSettings";
import { GenerationBulkReview } from "./GenerationBulkReview";
import { GenerationRecords } from "./GenerationRecords";
import { ActionForm, money, readable, RunAction, secondary, controlClass } from "./GenerationShared";

const emptyPage: GenerationPage<GenerationRecord> = { records: [], next_offset: null };
const pauseReasons: Record<string, string> = {
  activation_required: "AI has not completed its safety activation.",
  app_paused: "AI writing is paused in the shared settings.",
  owner_paused: "You paused AI writing.", manual_pause: "You paused AI writing.",
};

export function GenerationControl({ adminSection, onOpenBudget, onBusyChange, budgetContent, simple = false }: {
  adminSection?: 'writing' | 'budget';
  /** Lead with one plain status screen; every other control waits behind
   *  "Show all controls". Nothing is removed, only moved out of the way. */
  simple?: boolean;
  onOpenBudget?: () => void;
  onBusyChange?: (busy: boolean) => void;
  budgetContent?: ReactNode;
} = {}) {
  const [overview, setOverview] = useState<GenerationOverview | null>(null);
  const [leagues, setLeagues] = useState<GenerationSeries[]>([]);
  const [stopped, setStopped] = useState(emptyPage);
  const [held, setHeld] = useState(emptyPage);
  const [version, setVersion] = useState(0);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [action, setAction] = useState("");
  const [localView, setView] = useState('content');
  const [advanced, setAdvanced] = useState(false);
  const [resetting, setResetting] = useState<GenerationFeature | ''>('');
  const [budgetRecapVisited, setBudgetRecapVisited] = useState(false);
  const [budgetView, setBudgetView] = useState<'overview' | 'recap'>('overview');
  const view = adminSection === 'budget' ? 'spend' : adminSection === 'writing' && localView === 'spend' ? 'content' : localView;
  useEffect(() => { onBusyChange?.(busy); }, [busy, onBusyChange]);
  function openSpending(recap = false) {
    setBudgetView(recap ? 'recap' : 'overview');
    if (recap) setBudgetRecapVisited(true);
    if (onOpenBudget) onOpenBudget(); else setView('spend');
  }
  const [contentType, setContentType] = useState<GenerationFeature | ''>('');
  const [series, setSeries] = useState('');
  const [workView, setWorkView] = useState('review');
  function openAdvanced(nextView: string) { setAdvanced(true); setView(nextView); if (nextView === 'content') setWorkView('review'); }
  const [budgetSeriesId, setBudgetSeriesId] = useState<string>();
  const [budgetEpisodeId, setBudgetEpisodeId] = useState<string>();
  const [budgetRequestId, setBudgetRequestId] = useState(0);

  const mutationLock = useRef(false);

  const filterQuery = `${series ? `&series_id=${encodeURIComponent(series)}` : ''}${contentType ? `&feature=${contentType}` : ''}`;
  useEffect(() => {
    let current = true;
    setLoading(true); setError(""); setStopped(emptyPage); setHeld(emptyPage);
    async function registry() {
      const result: GenerationSeries[] = [];
      let offset: number | null = 0;
      while (offset !== null) {
        const page: GenerationPage<GenerationSeries> = await generationRequest(`/leagues?limit=100&offset=${offset}`);
        if (!current) return [];
        result.push(...page.records); offset = page.next_offset;
      }
      return result;
    }
    Promise.all([
      generationRequest<GenerationOverview>(), registry(),
      generationRequest<GenerationPage<GenerationRecord>>(`/records/jobs?limit=25&state=needs_attention${filterQuery}`),
      generationRequest<GenerationPage<GenerationRecord>>(`/records/jobs?limit=25&state=held${filterQuery}`),
    ]).then(([summary, registered, failed, paused]) => {
      if (current) { setOverview(summary); setLeagues(registered); setStopped(failed); setHeld(paused); }
    }).catch(err => { if (current) setError(err.message || "AI controls could not load. Reload to try again."); })
      .finally(() => { if (current) setLoading(false); });
    return () => { current = false; };
  }, [version, filterQuery]);

  const run: RunAction = async (callback, message, reload = true) => {
    if (mutationLock.current) throw new Error("Another change is being saved. Wait for it to finish.");
    mutationLock.current = true; setBusy(true); setNotice("");
    try { await callback(); setNotice(message); if (reload) setVersion(v => v + 1); }
    finally { mutationLock.current = false; setBusy(false); }
  };
  const blocked = busy || loading;
  const breakers = overview ? JSON.parse(overview.control.breakers_json || "{}") as Record<string, { open?: boolean }> : {};
  const eligibleLeagues = leagues.filter(l => l.lifecycle === "active" && !l.hold && !l.effective.policy.paused && !l.effective.blocked_by.length);
  const globallyPaused = !!overview && (overview.emergency_paused || !!overview.control.hold || !!overview.control.provider_hold || (overview.effective.policy.paused && !eligibleLeagues.length));
  const enabledModes = eligibleLeagues.flatMap(l => Object.entries(l.effective.policy.features).filter(([name, f]) => !f.paused && !breakers[name]?.open).map(([, f]) => f.mode));
  const automatic = enabledModes.includes("automatic"), manual = enabledModes.includes("manual");
  const heading = globallyPaused ? "AI is paused" : automatic ? "Automatic writing is enabled" : manual ? "Waiting for your approval" : "AI writing is off";
  const statusOnly = simple && adminSection !== 'budget';
  const openStops = (Object.keys(FEATURE_LABELS) as GenerationFeature[]).filter(f => breakers[f]?.open);
  const blockedProviders = (overview?.providers || []).filter(provider => provider.hold || provider.cooldown_until > Date.now() / 1000);
  const stoppedJobs = (overview?.jobs.needs_attention || 0) + (overview?.jobs.held || 0);
  // The worker sorts stopped work every few minutes: most of it retries by
  // itself, and only what it could not fix is left for the owner.
  const repair = overview?.self_repair?.checked_at ? overview.self_repair : null;
  const waiting = repair ? repair.owner || 0 : stoppedJobs;
  const reconnect = overview?.reconnect || [];
  const fixing = repair ? Math.max(0, stoppedJobs - waiting - (repair.reconnect || 0)) : 0;
  const reviewRows = [...stopped.records, ...held.records].filter((row, index, all) => all.findIndex(r => r.id === row.id) === index);
  function openRecapBudget(seriesId: string, episodeId?: string) {
    setBudgetSeriesId(seriesId); setBudgetEpisodeId(episodeId); setBudgetRequestId(value => value + 1); openSpending(true);
  }

  const contentTypes: { value: GenerationFeature | ''; label: string; description: string }[] = [
    { value: '', label: 'All work', description: 'Writing and data refreshes' },
    { value: 'recap_video', label: 'Weekly recap', description: 'Scripts, media and publication' },
    { value: 'analyst', label: 'Weekly Analyst', description: 'Weekly league coverage' },
    { value: 'trade_story', label: 'Trade stories', description: 'Every move, with context' },
    { value: 'gm_rating_blurb', label: 'GM profiles', description: 'The managers behind the moves' },
    { value: 'franchise_blurb', label: 'Franchise outlooks', description: 'Where each team is headed' },
  ];
  const scopeName = leagues.find(league => league.id === series)?.name || 'All leagues';
  function openRecapEpisode(seriesId: string) {
    setSeries(seriesId); setContentType('recap_video'); setWorkView('episodes'); setView('content');
  }
  async function loadMore(state: 'needs_attention' | 'held') {
    const page = state === 'held' ? held : stopped;
    if (page.next_offset === null) return;
    setBusy(true); setError('');
    try {
      const more = await generationRequest<GenerationPage<GenerationRecord>>(`/records/jobs?limit=25&state=${state}&offset=${page.next_offset}${filterQuery}`);
      const update = state === 'held' ? setHeld : setStopped;
      update(old => ({ records: [...old.records, ...more.records], next_offset: more.next_offset }));
    } catch (err) { setError(err instanceof Error ? err.message : 'More review work could not load. Try again.'); }
    finally { setBusy(false); }
  }
  return <section className={`${styles.studio} ${adminSection ? styles.embedded : ""}`} aria-labelledby="generation-title">
    <header className={styles.header}>
      <div><h2 id="generation-title">{adminSection === "budget" ? "Monthly LLM budget" : "AI writing"}</h2><p>{adminSection === "budget" ? "App-wide spending and recap limits, in one place." : "Your leagues’ writing, from first draft to publication."}</p></div>
      {adminSection !== "budget" && <div className={styles.headerActions}><button className={secondary} disabled={blocked} onClick={() => setVersion(v => v + 1)}>Reload status</button><button className={secondary} disabled={blocked} onClick={() => setAction(action === 'pause' ? '' : 'pause')}>Pause all AI writing</button></div>}
    </header>
    {adminSection && <div hidden={adminSection !== 'budget'}>
      <div className={styles.workNav} aria-label="Budget views"><button aria-pressed={budgetView === 'overview'} disabled={busy} onClick={() => setBudgetView('overview')}>Spend overview</button><button aria-pressed={budgetView === 'recap'} disabled={busy} onClick={() => { setBudgetView('recap'); setBudgetRecapVisited(true); }}>Recap limits</button></div>
      <div hidden={budgetView !== 'overview'} className="space-y-6">{budgetContent}</div>
    </div>}
    {error && <p role="alert" className="mb-4 text-prose text-neg-strong">{error}</p>}
    {notice && <p role="status" className="mb-4 text-prose text-pos-strong">{notice}</p>}
    {loading && <p role="status" className="mb-4 text-prose text-dim">Checking AI status…</p>}
    {overview && <>
      {statusOnly && <section className={styles.simple} aria-labelledby="generation-status-title">
        <h3 id="generation-status-title">{heading}</h3>
        <ul className={styles.needs} aria-label="Needs you">
          {overview.emergency_paused && <li><div><strong>The deployment safety switch is on</strong><p>Turn off the emergency pause in Railway. Nothing here can override it.</p></div></li>}
          {globallyPaused && overview.effective.blocked_by.map(reason => <li key={reason}><div><strong>{pauseReasons[reason] || `Writing is blocked: ${readable(reason)}.`}</strong><p>Paid writing stays off until this is cleared.</p></div><button className={secondary} disabled={busy} onClick={() => openAdvanced('recovery')}>Open recovery</button></li>)}
          {blockedProviders.map(provider => <li key={provider.provider + ':' + provider.account_key}><div><strong>{provider.provider} is blocked</strong><p>{provider.hold ? readable(provider.hold) : 'Rate limited'}. Writing that needs it waits.</p></div><button className={secondary} disabled={busy} onClick={() => openAdvanced('recovery')}>Open recovery</button></li>)}
          {openStops.map(f => <li key={f}><div><strong>{FEATURE_LABELS[f]} stopped itself</strong><p>It failed several times in a row, so its paid writing switched off. It tests itself with one job after a wait, up to three times. Restart it to skip the wait.</p>
            {resetting === f && <ActionForm title={`Restart ${FEATURE_LABELS[f]}`} description="This turns paid writing back on for this feature. If it keeps failing, it stops itself again." submitLabel={`Restart ${FEATURE_LABELS[f]}`} defaultReason="Restarted from the status screen" busy={blocked} onCancel={() => setResetting('')} onSubmit={reason => run(() => generationRequest('/control', { action: 'reset_breaker', feature: f, expected_revision: overview.control.revision, reason, workers_stopped: false }), `${FEATURE_LABELS[f]} restarted.`)} />}</div>
            {resetting !== f && <button className={secondary} disabled={blocked} onClick={() => setResetting(f)}>Restart</button>}</li>)}
          {reconnect.map(league => <li key={league.league_id}><div><strong>{league.name || `League ${league.league_id}`} needs Yahoo reconnected</strong><p>{league.members.map(member => `${member.name} ${member.reason}`).join('. ')}. Only this league waits{league.waiting_jobs ? `, with ${league.waiting_jobs} stopped ${league.waiting_jobs === 1 ? 'job' : 'jobs'}` : ''}. Its pages keep showing the last saved data, and its work continues by itself once a member signs in to Yahoo again.</p></div></li>)}
          {waiting > 0 && <li><div><strong>{waiting === 1 ? '1 job is' : `${waiting} jobs are`} waiting on you</strong><p>{repair ? 'The app could not fix these by itself. They need a spending decision or a closer look.' : `${overview.jobs.needs_attention || 0} stopped and ${overview.jobs.held || 0} paused, across all leagues.`}</p></div><button className={secondary} disabled={busy} onClick={() => openAdvanced('content')}>Review</button></li>}
          {overview.unknown_cost_attempts > 0 && <li><div><strong>{overview.unknown_cost_attempts === 1 ? '1 request has' : `${overview.unknown_cost_attempts} requests have`} an unknown cost</strong><p>The provider never confirmed the cost, so spend may be understated.</p></div><button className={secondary} disabled={busy} onClick={() => openAdvanced('recovery')}>Open recovery</button></li>}
          {!overview.emergency_paused && !(globallyPaused && overview.effective.blocked_by.length) && !blockedProviders.length && !openStops.length && !waiting && !reconnect.length && !overview.unknown_cost_attempts && <li><div><strong>Nothing needs you</strong><p>Writing and data refreshes are running normally.</p></div></li>}
        </ul>
        {fixing > 0 && <p className={styles.spend}>{fixing === 1 ? '1 job is retrying or waiting by itself' : `${fixing} jobs are retrying or waiting by themselves`}. Nothing to do.</p>}
        <p className={styles.spend}>Tracked AI spend <button disabled={busy} onClick={() => openSpending()}><strong className="font-mono">{money(overview.known_cost_microusd)}</strong></button></p>
        {action === 'pause' && <ActionForm title="Pause all AI writing" description="Block new paid requests across every league. Requests already sent may still finish and incur charges. Data refreshes continue separately." submitLabel="Confirm pause" busy={blocked} onCancel={() => setAction('')} onSubmit={reason => run(() => generationRequest('/control', { action: 'pause', feature: '', expected_revision: overview.control.revision, reason, workers_stopped: false }), 'AI writing paused across all leagues.')} />}
        <button className={styles.more} aria-expanded={advanced} aria-controls="generation-all-controls" disabled={busy} onClick={() => setAdvanced(open => !open)}>{advanced ? 'Hide all controls' : 'Show all controls'}</button>
      </section>}
      {(!statusOnly || advanced) && <div id="generation-all-controls">
      {adminSection !== "budget" && !simple && <><div className={styles.status}><div><h3>{heading}</h3><span>{overview.jobs.needs_attention || 0} stopped · {overview.jobs.held || 0} held · Across all leagues</span></div><button disabled={busy} onClick={() => openSpending()}>Tracked AI spend: <strong className="font-mono">{money(overview.known_cost_microusd)}</strong></button></div>
      {overview.emergency_paused && <p className={styles.warning}>The deployment safety switch is on. Turn off the emergency pause in Railway before activating AI here.</p>}
      {globallyPaused && overview.effective.blocked_by.length > 0 && <ul className={styles.warning}>{overview.effective.blocked_by.map(reason => <li key={reason}>{pauseReasons[reason] || `Writing is blocked: ${readable(reason)}.`}</li>)}</ul>}
      {(overview.providers || []).filter(provider => provider.hold || provider.cooldown_until > Date.now() / 1000).map(provider => <p key={provider.provider + ':' + provider.account_key} className={styles.warning}>{provider.provider} / {provider.account_key} is blocked: {provider.hold ? readable(provider.hold) : 'rate limited'}. Review this account under Recovery.</p>)}
      {(Object.keys(FEATURE_LABELS) as GenerationFeature[]).filter(f => breakers[f]?.open).map(f => <p key={f} className={styles.warning}>{FEATURE_LABELS[f]} is stopped after repeated failures. Review the failed work, then reset its safety stop under Recovery.</p>)}
      {overview.unknown_cost_attempts > 0 && <p className="mb-4 text-prose text-warn-strong">{overview.unknown_cost_attempts} requests still have unknown cost. Review AI requests and costs under Recovery.</p>}
      {action === 'pause' && <ActionForm title="Pause all AI writing" description="Block new paid requests across every league. Requests already sent may still finish and incur charges. Data refreshes continue separately." submitLabel="Confirm pause" busy={blocked} onCancel={() => setAction('')} onSubmit={reason => run(() => generationRequest('/control', { action: 'pause', feature: '', expected_revision: overview.control.revision, reason, workers_stopped: false }), 'AI writing paused across all leagues.')} />}
      </>}
      {adminSection !== "budget" && <nav className={styles.nav} aria-label="AI writing views">{Object.entries({ content: 'Content', rules: 'Writing rules', spend: 'Spend & limits', activity: 'Activity', recovery: 'Recovery' }).filter(([key]) => !adminSection || key !== 'spend').map(([key, label]) => <button key={key} aria-current={view === key ? 'page' : undefined} disabled={busy} onClick={() => setView(key)}>{label}</button>)}</nav>}
      {(view === 'content' || (adminSection && localView === 'content')) && <div hidden={view !== 'content'}>
        <div className={styles.scope}><div><h3 className={styles.sectionTitle}>Content studio</h3><p className="mt-1 text-prose text-dim">Choose a content type to review its work.</p></div><label>Content for league<select className={controlClass} disabled={blocked} value={series} onChange={event => setSeries(event.target.value)}><option value="">All leagues</option>{leagues.map(league => <option key={league.id} value={league.id}>{league.name || 'Unnamed league'}</option>)}</select></label></div>
        <div className={styles.types} aria-label="Content workspaces">{contentTypes.map(type => <button key={type.value} aria-label={`${type.label} workspace`} aria-pressed={contentType === type.value} disabled={blocked} onClick={() => { setContentType(type.value); if (type.value === 'recap_video') setWorkView('episodes'); else if (workView === 'episodes') setWorkView('review'); }}>{type.label}<span>{type.description}</span></button>)}</div>
        <div className={styles.workNav} aria-label="Content tasks">
          {contentType === 'recap_video' && <button aria-pressed={workView === 'episodes'} disabled={busy} onClick={() => setWorkView('episodes')}>Episodes</button>}
          <button aria-pressed={workView === 'review'} disabled={busy} onClick={() => setWorkView('review')}>Review problems</button><button aria-pressed={workView === 'approvals'} disabled={busy} onClick={() => setWorkView('approvals')}>Start writing</button><button aria-pressed={workView === 'saved'} disabled={busy} onClick={() => setWorkView('saved')}>Saved content</button>
        </div>
        <div className={styles.columns}>
          <div className={styles.main}>
            {workView === 'episodes' && <><h3>Weekly recap</h3><GenerationRecapWorkspace key={series} leagues={leagues} busy={blocked} run={run} version={version} scopeSeries={series} budgetSeriesId={budgetSeriesId} initialEpisodeId={budgetEpisodeId} onRecapBudget={openRecapBudget} onActivity={() => setWorkView('review')} onStartWriting={() => setWorkView('approvals')} /></>}
            {workView === 'review' && <section role="region" aria-labelledby="generation-review-title"><h3 id="generation-review-title">Needs your review</h3><p className="mt-2 text-prose text-dim">{contentTypes.find(type => type.value === contentType)?.label} · {scopeName}</p>
              {!loading && !error && !reviewRows.length && <p className={styles.empty}>No stopped or held work in this workspace. Choose Start writing to review new or historical content.</p>}
              <GenerationBulkReview key={filterQuery} rows={reviewRows} leagues={leagues} busy={blocked} run={run} version={version} onRecapBudget={openRecapBudget} onRecapEpisode={openRecapEpisode} onWritingRules={() => setView('rules')} onActivity={() => setView('activity')} featureFilter={contentType || undefined} scopeSeries={series} hasMore={stopped.next_offset !== null || held.next_offset !== null} />
              {stopped.next_offset !== null && <button className={secondary} disabled={blocked} onClick={() => loadMore('needs_attention')}>Load more stopped work</button>}{held.next_offset !== null && <button className={secondary} disabled={blocked} onClick={() => loadMore('held')}>Load more paused work</button>}
              <GenerationRecords key={`delivery:${filterQuery}`} leagues={leagues} busy={blocked} run={run} version={version} initialKind="outbox" reviewOnly featureFilter={contentType || undefined} scopeSeries={series} />
            </section>}
            {workView === 'approvals' && <section role="region" aria-label="Manual content and catch-up"><h3>Start writing</h3><GenerationRecords key={`approvals:${filterQuery}`} leagues={leagues} busy={blocked} run={run} version={version} initialKind="candidates" onActivity={() => setView('activity')} featureFilter={contentType || undefined} scopeSeries={series} onRecapBudget={openRecapBudget} /></section>}
            {workView === 'saved' && <><h3>Saved content</h3><GenerationRecords key={`saved:${filterQuery}`} leagues={leagues} busy={blocked} run={run} version={version} initialKind="artifacts" featureFilter={contentType || undefined} scopeSeries={series} onRecapBudget={openRecapBudget} /></>}
          </div>
          <aside className={styles.aside}><section><h3>Writing rules</h3><p>{globallyPaused ? 'New paid writing is blocked. Resolve the pause before approving more work.' : 'Automatic covers new eligible events. Manual and historical work needs your approval.'}</p><button className={secondary} disabled={busy} onClick={() => setView('rules')}>Manage writing rules</button></section><section><h3>Spend & limits</h3><dl><div><dt>Tracked across all leagues</dt><dd>{money(overview.known_cost_microusd)}</dd></div><div><dt>Unknown request costs</dt><dd>{overview.unknown_cost_attempts}</dd></div></dl><p>Excludes earlier spending and unrecorded charges.</p><button className={secondary} disabled={busy} onClick={() => { if (series) openRecapBudget(series); else openSpending(); }}>Review spending limits</button></section></aside>
        </div>
      </div>}
      {view === 'rules' && <div className={styles.main}><h3>Writing rules</h3><GenerationSettings leagues={leagues} busy={blocked} run={run} version={version} /></div>}
      {((view === 'spend' && !adminSection) || (adminSection && budgetRecapVisited)) && <div hidden={view !== 'spend' || (!!adminSection && budgetView !== 'recap')} className={styles.main}><div className={styles.summary}><div><h3>Tracked AI spend</h3><p>All time, across all leagues. Excludes earlier spending and unrecorded charges. Recap limits below include reserved and carry-forward obligations.</p></div><strong>{money(overview.known_cost_microusd)}</strong></div><GenerationRecapWorkspace key={`budget-link:${budgetRequestId}`} leagues={leagues} busy={blocked} run={run} version={version} budgetSeriesId={budgetSeriesId} budgetRequestId={budgetRequestId} initialEpisodeId={budgetEpisodeId} budgets /></div>}
      {view === 'activity' && <div className={styles.main}><h3>Recent activity</h3><p className="mt-2 text-prose text-dim">What ran, when it ran, and how it ended.</p><GenerationRecords leagues={leagues} busy={blocked} run={run} version={version} onRecapBudget={openRecapBudget} onRecapEpisode={openRecapEpisode} /></div>}
      {view === 'recovery' && <div className={styles.main}><h3>Recovery & records</h3><p className="mt-2 text-prose text-dim">Provider receipts, delivery, and change history. Review the evidence before changing execution controls.</p><GenerationRecovery overview={overview} leagues={leagues} busy={blocked} run={run} version={version} /></div>}
      </div>}
    </>}
  </section>;
}
