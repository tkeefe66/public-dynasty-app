import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { AdminWorkspace } from '../components/admin/AdminWorkspace';
import { GenerationControl } from '../components/admin/GenerationControl';
import { FEATURE_LABELS } from '../lib/generation';

const request = vi.fn();
vi.mock('@/lib/api', () => ({ generationRequest: (...args: unknown[]) => request(...args) }));
const features = Object.fromEntries(Object.keys(FEATURE_LABELS).map(key => [key, { mode: 'manual', paused: false }]));
const effective = { policy: { paused: false, features }, sources: {}, blocked_by: [] };
beforeEach(() => {
  request.mockReset();
  request.mockImplementation(async (path = '') => {
    if (!path) return { control: { hold: '', provider_hold: '', breakers_json: '{}' }, effective, jobs: {}, known_cost_microusd: 0, unknown_cost_attempts: 0 };
    if (path.startsWith('/leagues')) return { records: [{ id: 'studio-league', name: 'Studio League', lifecycle: 'active', hold: '', effective, seasons: [] }], next_offset: null };
    if (path.startsWith('/policy')) return { value: {}, effective, revision: 1 };
    if (path.startsWith('/records/candidates')) return { records: [{ key: 'trade-one', label: 'Trade one', feature: 'trade_story', availability: 'available', reviewable: true }], next_offset: null };
    return { records: [], next_offset: null };
  });
});
afterEach(cleanup);

it('separates rules, spending, and content without buying writing during navigation', async () => {
  // Mutation: mount the old settings accordion with recap budgets inside writing rules.
  render(<GenerationControl />);
  const nav = await screen.findByRole('navigation', { name: 'AI writing views' });
  fireEvent.click(within(nav).getByRole('button', { name: 'Writing rules' }));
  expect(await screen.findByLabelText('Apply settings to')).toBeVisible();
  expect(screen.queryByRole('heading', { name: 'Weekly Analyst recap limits' })).not.toBeInTheDocument();
  fireEvent.click(within(nav).getByRole('button', { name: 'Spend & limits' }));
  expect(await screen.findByLabelText('Recap limits for league')).toBeVisible();
  expect(screen.queryByLabelText('Trade stories mode')).not.toBeInTheDocument();
  expect(request.mock.calls.filter(call => call[1])).toHaveLength(0);
});

it('keeps selection across pages inside the selected content type and resets it when changing type', async () => {
  // Mutation: omit the content filter from Select all, or retain a paid preview after switching workspaces.
  render(<GenerationControl />);
  fireEvent.click(await screen.findByRole('button', { name: 'Trade stories workspace' }));
  fireEvent.click(screen.getByRole('button', { name: 'Start writing' }));
  await waitFor(() => expect(screen.getByRole('button', { name: 'Select all available content' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: 'Select all available content' }));
  await screen.findByRole('button', { name: 'Review & approve 1 item' });
  expect(request).toHaveBeenCalledWith('/records/candidates?limit=100&offset=0&view=review&feature=trade_story');
  fireEvent.click(screen.getByRole('button', { name: 'GM profiles workspace' }));
  await screen.findByRole('button', { name: 'Review & approve 0 items' });
  expect(request).toHaveBeenCalledWith('/records/candidates?limit=25&offset=0&view=review&feature=gm_rating_blurb');
  expect(request.mock.calls.some(call => call[0] === '/campaigns/apply')).toBe(false);
});

it('keeps the studio league and older recap episode when opening its limits', async () => {
  // Mutation: keep an independent recap league picker, or discard the episode ID at the budget navigation boundary.
  const normal = request.getMockImplementation()!;
  request.mockImplementation(async (path = '', ...args) => {
    if (path.startsWith('/leagues')) return { records: ['studio-league', 'other-league'].map(id => ({ id, name: id, lifecycle: 'active', hold: '', effective, seasons: [] })), next_offset: null };
    if (path.startsWith('/recap-episodes?') && path.includes('other-league')) return { records: [{ episode_id: 'other-episode', season: 2026, week: 5 }] };
    if (path.startsWith('/recap-episodes?')) return { records: [{ episode_id: 'new-episode', season: 2026, week: 5 }, { episode_id: 'old-episode', season: 2026, week: 4 }] };
    if (path.startsWith('/recap-episodes/')) return { episode: {}, stage: null, attempts: [], qualification: { passed: 0, required: 3 }, reason: 'recap_budget_video_episode', actions: [] };
    if (path.startsWith('/recap-budgets')) return { caps: {}, balances: {}, month_key: '2026-10', app_limit: { balance: {} }, enforcement_state: { active: true } };
    return normal(path, ...args);
  });
  render(<GenerationControl />);
  fireEvent.change(await screen.findByLabelText('Content for league'), { target: { value: 'studio-league' } });
  await waitFor(() => expect(screen.getByRole('button', { name: 'Weekly recap workspace' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: 'Weekly recap workspace' }));
  expect(screen.queryByLabelText('Recap episode for league')).not.toBeInTheDocument();
  fireEvent.change(await screen.findByLabelText('Episode'), { target: { value: 'old-episode' } });
  await waitFor(() => expect(request).toHaveBeenCalledWith('/recap-episodes/old-episode'));
  fireEvent.click(await screen.findByRole('button', { name: 'Edit recap limits' }));
  await waitFor(() => expect(request).toHaveBeenCalledWith('/recap-budgets/studio-league?episode_id=old-episode'));
  expect(screen.getByLabelText('Episode')).toHaveValue('old-episode');
  fireEvent.click(screen.getByRole('button', { name: 'Content' }));
  await waitFor(() => expect(screen.getByLabelText('Episode')).toHaveValue('old-episode'));
  fireEvent.change(screen.getByLabelText('Content for league'), { target: { value: 'other-league' } });
  await waitFor(() => expect(screen.getByLabelText('Episode')).toHaveValue('other-episode'));
  fireEvent.click(screen.getByRole('button', { name: 'Review spending limits' }));
  await waitFor(() => expect(request).toHaveBeenCalledWith('/recap-budgets/other-league?episode_id=other-episode'));
  expect(screen.getByLabelText('Episode')).toHaveValue('other-episode');
  expect(request.mock.calls.filter(call => call[1])).toHaveLength(0);
});

it('routes recap limits through the Admin budget tab while preserving league and older episode', async () => {
  // Mutation: keep an independent recap league picker, or discard the episode ID at the budget navigation boundary.
  const normal = request.getMockImplementation()!;
  request.mockImplementation(async (path = '', ...args) => {
    if (path.startsWith('/leagues')) return { records: ['studio-league', 'other-league'].map(id => ({ id, name: id, lifecycle: 'active', hold: '', effective, seasons: [] })), next_offset: null };
    if (path.startsWith('/recap-episodes?') && path.includes('other-league')) return { records: [{ episode_id: 'other-episode', season: 2026, week: 5 }] };
    if (path.startsWith('/recap-episodes?')) return { records: [{ episode_id: 'new-episode', season: 2026, week: 5 }, { episode_id: 'old-episode', season: 2026, week: 4 }] };
    if (path.startsWith('/recap-episodes/')) return { episode: {}, stage: null, attempts: [], qualification: { passed: 0, required: 3 }, reason: 'recap_budget_video_episode', actions: [] };
    if (path.startsWith('/recap-budgets')) return { caps: {}, balances: {}, month_key: '2026-10', app_limit: { balance: {} }, enforcement_state: { active: true } };
    return normal(path, ...args);
  });
  window.history.replaceState(null, '', '/admin');
  render(<AdminWorkspace counts={{ leagues: 2, users: 1 }} backup={null} leagues={<p>League report</p>} users={<p>User report</p>} budget={<p>App-wide spending</p>} />);
  fireEvent.click(await screen.findByRole('button', { name: 'Show all controls' }));
  expect(screen.getByRole('tab', { name: 'AI writing' })).toHaveAttribute('aria-selected', 'true');
  fireEvent.change(await screen.findByRole('combobox', { name: 'Content for league' }), { target: { value: 'studio-league' } });
  await waitFor(() => expect(screen.getByRole('button', { name: 'Weekly recap workspace' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: 'Weekly recap workspace' }));
  expect(screen.queryByLabelText('Recap episode for league')).not.toBeInTheDocument();
  fireEvent.change(await screen.findByRole('combobox', { name: 'Episode' }), { target: { value: 'old-episode' } });
  await waitFor(() => expect(request).toHaveBeenCalledWith('/recap-episodes/old-episode'));
  fireEvent.click(screen.getByRole('tab', { name: 'Monthly LLM budget' }));
  fireEvent.click(screen.getByRole('tab', { name: 'AI writing' }));
  await waitFor(() => expect(screen.getByRole('combobox', { name: 'Episode' })).toHaveValue('old-episode'));
  fireEvent.click(await screen.findByRole('button', { name: 'Edit recap limits' }));
  await waitFor(() => expect(request).toHaveBeenCalledWith('/recap-budgets/studio-league?episode_id=old-episode'));
  expect(screen.getByRole('combobox', { name: 'Episode' })).toHaveValue('old-episode');
  expect(screen.getByRole('tab', { name: 'Monthly LLM budget' })).toHaveAttribute('aria-selected', 'true');
  expect(screen.queryByRole('navigation', { name: 'AI writing views' })).not.toBeInTheDocument();
  // Mutation: omit the deep-link request key after preserving the budget workspace.
  fireEvent.change(screen.getByRole('combobox', { name: 'Episode' }), { target: { value: 'new-episode' } });
  fireEvent.click(screen.getByRole('tab', { name: 'AI writing' }));
  fireEvent.click(screen.getByRole('button', { name: 'Edit recap limits' }));
  await waitFor(() => expect(screen.getByRole('combobox', { name: 'Episode' })).toHaveValue('old-episode'));
  fireEvent.click(screen.getByRole('tab', { name: 'AI writing' }));
  expect(screen.queryByRole('button', { name: 'Spend & limits' })).not.toBeInTheDocument();
  await waitFor(() => expect(screen.getByRole('combobox', { name: 'Episode' })).toHaveValue('old-episode'));
  fireEvent.change(screen.getByRole('combobox', { name: 'Content for league' }), { target: { value: 'other-league' } });
  await waitFor(() => expect(screen.getByRole('combobox', { name: 'Episode' })).toHaveValue('other-episode'));
  fireEvent.click(screen.getByRole('button', { name: 'Review spending limits' }));
  await waitFor(() => expect(request).toHaveBeenCalledWith('/recap-budgets/other-league?episode_id=other-episode'));
  expect(screen.getByRole('combobox', { name: 'Episode' })).toHaveValue('other-episode');
  fireEvent.change(screen.getByRole('combobox', { name: 'Recap limits for league' }), { target: { value: 'studio-league' } });
  await waitFor(() => expect(screen.getByRole('combobox', { name: 'Episode' })).toHaveValue('new-episode'));
  fireEvent.change(screen.getByRole('combobox', { name: 'Episode' }), { target: { value: 'old-episode' } });
  fireEvent.click(screen.getByRole('button', { name: 'Spend overview' }));
  fireEvent.click(screen.getByRole('button', { name: 'Recap limits' }));
  expect(screen.getByRole('combobox', { name: 'Episode' })).toHaveValue('old-episode');
  expect(screen.getByRole('combobox', { name: 'Recap limits for league' })).toHaveValue('studio-league');
  fireEvent.click(screen.getByRole('button', { name: 'Spend overview' }));
  expect(screen.getByText('App-wide spending')).toBeVisible();
  fireEvent.click(screen.getByRole('tab', { name: /Leagues/ }));
  expect(screen.getByText('League report')).toBeVisible();
  fireEvent.click(screen.getByRole('tab', { name: 'AI writing' }));
  expect(screen.getByRole('combobox', { name: 'Content for league' })).toHaveValue('other-league');
  await waitFor(() => expect(screen.getByRole('combobox', { name: 'Episode' })).toHaveValue('other-episode'));
  expect(request.mock.calls.filter(call => call[1])).toHaveLength(0);
  window.history.replaceState(null, '', '/admin');
});

it('leads Admin with one plain status screen and keeps every control one click away', async () => {
  // Mutation: render the five-view navigation and content studio by default again.
  request.mockImplementation(async (path = '') => {
    if (!path) return { control: { hold: '', provider_hold: '', breakers_json: JSON.stringify({ analyst: { open: true } }), revision: 7 }, effective, jobs: { needs_attention: 15, held: 32 }, known_cost_microusd: 29182600, unknown_cost_attempts: 1 };
    if (path.startsWith('/leagues')) return { records: [{ id: 'studio-league', name: 'Studio League', lifecycle: 'active', hold: '', effective, seasons: [] }], next_offset: null };
    return { records: [], next_offset: null };
  });
  render(<AdminWorkspace counts={{ leagues: 2, users: 1 }} backup={null} leagues={<p>League report</p>} users={<p>User report</p>} budget={<p>App-wide spending</p>} />);
  const needs = await screen.findByRole('list', { name: 'Needs you' });
  expect(within(needs).getAllByRole('listitem')).toHaveLength(3);
  expect(within(needs).getByText('47 jobs are waiting on you')).toBeVisible();
  expect(within(needs).getByText('15 stopped and 32 paused, across all leagues.')).toBeVisible();
  expect(screen.getByText('$29.1826')).toBeVisible();
  expect(screen.queryByRole('navigation', { name: 'AI writing views' })).not.toBeInTheDocument();
  expect(screen.queryByRole('heading', { name: 'Content studio' })).not.toBeInTheDocument();
  // Restarting a stopped feature asks once, then sends exactly that feature.
  fireEvent.click(within(needs).getByRole('button', { name: 'Restart' }));
  expect(request.mock.calls.filter(call => call[1])).toHaveLength(0);
  fireEvent.click(screen.getByRole('button', { name: 'Restart Weekly Analyst' }));
  await waitFor(() => expect(request).toHaveBeenCalledWith('/control', { action: 'reset_breaker', feature: 'analyst', expected_revision: 7, reason: 'Restarted from the status screen', workers_stopped: false }));
  fireEvent.click(within(await screen.findByRole('list', { name: 'Needs you' })).getByRole('button', { name: 'Review' }));
  expect(await screen.findByRole('navigation', { name: 'AI writing views' })).toBeVisible();
  expect(await screen.findByRole('heading', { name: 'Needs your review' })).toBeVisible();
  fireEvent.click(screen.getByRole('button', { name: 'Hide all controls' }));
  expect(screen.queryByRole('navigation', { name: 'AI writing views' })).not.toBeInTheDocument();
});

it('counts only what self-repair could not fix as waiting on the owner', async () => {
  // Mutation: count every stopped job again, including the ones retrying by themselves.
  request.mockImplementation(async (path = '') => {
    if (!path) return { control: { hold: '', provider_hold: '', breakers_json: '{}', revision: 7 }, effective, jobs: { needs_attention: 15, held: 32 }, self_repair: { repaired: 3, cleared: 1, waiting: 40, owner: 3, checked_at: 1 }, known_cost_microusd: 0, unknown_cost_attempts: 0 };
    return { records: [], next_offset: null };
  });
  render(<AdminWorkspace counts={{ leagues: 2, users: 1 }} backup={null} leagues={<p>League report</p>} users={<p>User report</p>} budget={<p>App-wide spending</p>} />);
  const needs = await screen.findByRole('list', { name: 'Needs you' });
  expect(within(needs).getByText('3 jobs are waiting on you')).toBeVisible();
  expect(screen.getByText('44 jobs are retrying or waiting by themselves. Nothing to do.')).toBeVisible();
});

it('names each league that needs Yahoo reconnected and does not call its jobs self-fixing', async () => {
  // Mutation: fold reconnect jobs into "retrying by themselves", which they are not.
  request.mockImplementation(async (path = '') => {
    if (!path) return { control: { hold: '', provider_hold: '', breakers_json: '{}', revision: 7 }, effective, jobs: { held: 12 }, self_repair: { repaired: 0, cleared: 0, waiting: 1, owner: 0, reconnect: 11, checked_at: 1 }, reconnect: [{ league_id: '470.l.1', name: 'Synthetic Yahoo', members: [{ name: 'Sam', reason: 'Yahoo refused the saved sign-in' }], waiting_jobs: 11 }], known_cost_microusd: 0, unknown_cost_attempts: 0 };
    return { records: [], next_offset: null };
  });
  render(<AdminWorkspace counts={{ leagues: 2, users: 1 }} backup={null} leagues={<p>League report</p>} users={<p>User report</p>} budget={<p>App-wide spending</p>} />);
  const needs = await screen.findByRole('list', { name: 'Needs you' });
  expect(within(needs).getByText('Synthetic Yahoo needs Yahoo reconnected')).toBeVisible();
  expect(within(needs).getByText(/Sam Yahoo refused the saved sign-in\. Only this league waits, with 11 stopped jobs/)).toBeVisible();
  expect(within(needs).queryByText('Nothing needs you')).not.toBeInTheDocument();
  expect(screen.getByText('1 job is retrying or waiting by itself. Nothing to do.')).toBeVisible();
});

it('says so plainly when nothing needs the owner', async () => {
  render(<AdminWorkspace counts={{ leagues: 2, users: 1 }} backup={null} leagues={<p>League report</p>} users={<p>User report</p>} budget={<p>App-wide spending</p>} />);
  const needs = await screen.findByRole('list', { name: 'Needs you' });
  expect(within(needs).getAllByRole('listitem')).toHaveLength(1);
  expect(within(needs).getByText('Nothing needs you')).toBeVisible();
  expect(within(needs).queryByRole('button')).not.toBeInTheDocument();
});
