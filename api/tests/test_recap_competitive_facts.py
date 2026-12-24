"""Period evidence must not drift when next week's live roster changes."""
import copy
import json

import pytest

from app.services.generation.recap_models import RecapEpisode, RecapObservation, RecapPublication
from app.services.generation.store import dump
from app.services.recap_video.readiness import competitive_digest
from tests.test_recap_readiness import snapshot
from tests.test_recap_publication import ready_article, legacy_for_canonical


def live_change(source):
    changed = copy.deepcopy(source)
    changed['participants'][0].update(starters=['next-week'], players=['new-player'],
        settings={'wins': 5, 'fpts': 979}, metadata={'record': 'WLWWWW'}, reserve=['injured'])
    changed['rules'] = {**changed.get('rules', {}), 'leg': 7, 'last_report': 6, 'last_scored_leg': 6}
    changed['bracket']['winners'] = [{'r': 1, 'm': 1, 't1': 2, 't2': 1}]
    return changed


def test_live_roster_and_projected_bracket_do_not_change_historical_facts():
    # Mutation: hash complete live roster/settings/bracket instead of period evidence.
    source = snapshot()
    assert competitive_digest(source) == competitive_digest(live_change(source))


def test_inventory_revision_alone_does_not_reset_completed_period_stability():
    from app.services.recap_video.readiness import evaluate_readiness
    old = snapshot()
    changed = {**old, 'schedule_revision': 'next-week-schedule-refresh'}
    assert competitive_digest(old) == competitive_digest(changed)
    assert evaluate_readiness(changed, old, 4600).ready


@pytest.mark.asyncio
async def test_schedule_metadata_rollout_preserves_existing_authority(maker, tmp_path, monkeypatch):
    from app.services.generation.store import digest
    from app.services.recap_video.readiness import competitive_facts
    from app.services.recap_video.corrections import observe_correction
    ident = await ready_article(maker, tmp_path, monkeypatch)
    legacy, _ = await legacy_for_canonical(maker)
    async with maker.begin() as db:
        episode = await db.get(RecapEpisode, ident)
        old = await db.get(RecapObservation, episode.latest_observation_id)
        source = json.loads(old.snapshot_json)
        old_hash = digest({**competitive_facts(source), 'schedule_revision': source['schedule_revision']})
        old.facts_digest = episode.facts_digest = old_hash
        result = await observe_correction(db, ident, {**source, 'schedule_revision': 'updated-inventory'}, 6400)
        assert result['withdrawn'] == []
        assert episode.facts_digest == old_hash
        assert not (await db.get(RecapPublication, legacy)).withdrawn


@pytest.mark.parametrize('field', ['score', 'starter', 'owner', 'scoring', 'postseason'])
def test_competitive_changes_remain_detectable(field):
    # Mutation: drop actual period scores, lineup, ownership, scoring or playoff evidence.
    source = snapshot()
    changed = copy.deepcopy(source)
    if field == 'score':
        changed['scores']['4'][0]['points'] = '101.01'
    elif field == 'starter':
        changed['scores']['4'][0]['starters'][0] = 'replacement'
    elif field == 'owner':
        changed['participants'][0]['owner_id'] = 'replacement-owner'
    elif field == 'scoring':
        changed['scoring_settings'] = {'rec': 2}
    else:
        source['phase'] = changed['phase'] = 'post'
        changed['bracket']['winners'] = [{'r': 1, 'm': 1, 't1': 2, 't2': 1}]
    assert competitive_digest(source) != competitive_digest(changed)


@pytest.mark.asyncio
async def test_live_change_does_not_withdraw_existing_legacy_digest(maker, tmp_path, monkeypatch):
    # Mutation: compare old raw stored hash to new semantic hash and withdraw on rollout.
    from app.services.generation.store import digest
    from app.services.recap_video.readiness import FACT_FIELDS
    from app.services.recap_video.corrections import observe_correction
    ident = await ready_article(maker, tmp_path, monkeypatch)
    legacy, _ = await legacy_for_canonical(maker)
    async with maker.begin() as db:
        episode = await db.get(RecapEpisode, ident)
        old = await db.get(RecapObservation, episode.latest_observation_id)
        source = json.loads(old.snapshot_json)
        source['participants'][0]['starters'] = ['previous-live-player']
        old.snapshot_json = dump(source)
        old.snapshot_digest = digest(source)
        episode.facts_digest = digest({k: source.get(k) for k in FACT_FIELDS})
        old.facts_digest = episode.facts_digest
        authority_digest = episode.facts_digest
        result = await observe_correction(db, ident, live_change(source), 6400)
        assert result['withdrawn'] == []
        assert not (await db.get(RecapPublication, legacy)).withdrawn
        assert episode.hold != 'recap_facts_changed'
        assert episode.facts_digest == authority_digest
        again = live_change(source)
        again['participants'][0]['players'] = ['another-live-change']
        await observe_correction(db, ident, again, 10400)
        assert episode.facts_digest == authority_digest
        assert not (await db.get(RecapPublication, legacy)).withdrawn
        from app.services.recap_video.readiness import require_readiness
        assert await require_readiness(db, episode.series_id, {
            'season': episode.season, 'week': episode.week,
            'period_id': episode.period_id, 'recap_facts_digest': authority_digest}) is episode


def test_generation_source_omits_live_stats_but_retains_period_lineups():
    # Mutation: fix hash but still feed future cumulative stats/lineups to the writer.
    from app.services.recap_video.collector import source_facts
    source = live_change(snapshot())
    facts = source_facts(source)
    assert 'settings' not in facts['participants'][0]
    assert 'starters' not in facts['participants'][0]
    assert facts['scores'] == source['scores']


@pytest.mark.asyncio
async def test_corrected_historical_starter_still_withdraws(maker, tmp_path, monkeypatch):
    # Mutation: exclude historical matchup starters together with the live lineup.
    from app.services.recap_video.corrections import observe_correction
    from app.services.recap_video.periods import build_participants
    ident = await ready_article(maker, tmp_path, monkeypatch)
    legacy, _ = await legacy_for_canonical(maker)
    async with maker.begin() as db:
        episode = await db.get(RecapEpisode, ident)
        source = json.loads((await db.get(RecapObservation, episode.latest_observation_id)).snapshot_json)
        starters = source['scores']['4'][0]['starters']
        starters[0], starters[1] = starters[1], starters[0]
        source.update(build_participants(source['participants'], source['scores'], source['bracket'], source))
        result = await observe_correction(db, ident, source, 6400)
        assert result['withdrawn'] == [legacy]
        assert (await db.get(RecapPublication, legacy)).withdrawn


@pytest.mark.asyncio
async def test_source_outage_then_identical_facts_does_not_withdraw(maker, tmp_path, monkeypatch):
    # Mutation: replace known facts with incomplete fetch hash, then call recovery a correction.
    from app.services.recap_video.corrections import observe_correction
    ident = await ready_article(maker, tmp_path, monkeypatch)
    legacy, _ = await legacy_for_canonical(maker)
    async with maker.begin() as db:
        episode = await db.get(RecapEpisode, ident)
        source = json.loads((await db.get(RecapObservation, episode.latest_observation_id)).snapshot_json)
        original = episode.facts_digest
        await observe_correction(db, ident, {**source, 'observed_games': []}, 6400)
        assert episode.facts_digest == original
        await observe_correction(db, ident, source, 10400)
        assert not (await db.get(RecapPublication, legacy)).withdrawn
        assert episode.hold != 'recap_facts_changed'


def test_renames_bench_and_later_rounds_are_not_corrections():
    # Mutation: compare everything the writer is given instead of what can make it wrong.
    source = snapshot()
    source.update(phase='post', round=1, scoring_settings={'rec': 1.0, 'bonus': 0},
        rules={'playoff_week_start': 15, 'waiver_budget': 100},
        bracket={'ok': True, 'winners': [{'r': 1, 'm': 1, 't1': 1, 't2': 2, 'w': 1, 'l': 2},
                                         {'r': 2, 'm': 2, 't1': 1, 't2': None}], 'losers': []})
    changed = copy.deepcopy(source)
    changed['participants'][0]['owner_name'] = 'A new team name'
    changed['scores']['4'][0]['players_points']['p3'] = '19.9'
    changed['roster_positions'].append('BN')
    changed['rules']['waiver_budget'] = 200
    changed['scoring_settings']['new_key'] = 0
    changed['bracket']['winners'][1].update(t2=3, w=3, l=1)
    assert competitive_digest(source) == competitive_digest(changed)
    changed['bracket']['winners'][0].update(w=2, l=1)
    assert competitive_digest(source) != competitive_digest(changed)


async def seed_period_article(db, ident, source, *, contract=True):
    """Give the episode a published article written from its own week."""
    from app.services.generation.models import ArtifactHead, ContentArtifact
    from app.services.generation.store import digest
    from app.services.recap_video.collector import edition_from_snapshot
    artifact = await db.get(ContentArtifact, 'article')
    edition = edition_from_snapshot(source, generated_at=5000)
    edition.update(edition_type='roast', markdown='A roast.')
    if not contract:
        edition['facts'].pop('text_contract')
    artifact.payload_json, artifact.digest = dump(edition), digest(edition)
    assert (await db.get(ArtifactHead, artifact.subject)).artifact_id == 'article'
    (await db.get(RecapEpisode, ident)).article_digest = artifact.digest


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['no_article', 'same_text', 'own_week_changed', 'older_contract'])
async def test_a_correction_label_lasts_only_while_something_needs_correcting(maker, tmp_path, monkeypatch, state):
    # Mutation: keep the hold for good, as twenty weeks did in December 2026.
    from app.services.generation.models import ArtifactHead
    from app.services.recap_video.corrections import remaining_correction
    from sqlalchemy import delete
    ident = await ready_article(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        episode = await db.get(RecapEpisode, ident)
        source = json.loads((await db.get(RecapObservation, episode.latest_observation_id)).snapshot_json)
        await db.execute(delete(RecapPublication))
        from app.services.generation.recap_models import RecapStage
        await db.execute(delete(RecapStage))
        db.add(RecapStage(episode_id=ident, script_id='', kind='preflight', state='held', revision=1,
            operation_id='check', input_json='{}', input_digest='i', policy_digest='p'))
        if state == 'no_article':
            episode.article_digest = ''
            await db.execute(delete(ArtifactHead))
        else:
            await seed_period_article(db, ident, source, contract=state != 'older_contract')
        if state == 'own_week_changed':
            source['scores']['4'][0]['points'] = '99.000'
        expected = {'no_article': '', 'same_text': '', 'own_week_changed': 'recap_facts_changed',
                    'older_contract': 'recap_dependency_changed'}[state]
        assert await remaining_correction(db, episode, source, 'recap_dependency_changed') == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['no_article', 'period_article', 'unproven_article'])
async def test_an_earlier_change_only_reaches_recaps_that_could_quote_it(maker, tmp_path, monkeypatch, kind):
    from app.services.recap_video.corrections import needs_earlier_weeks
    ident = await ready_article(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        episode = await db.get(RecapEpisode, ident)
        source = json.loads((await db.get(RecapObservation, episode.latest_observation_id)).snapshot_json)
        if kind == 'no_article':
            later = RecapEpisode(episode_id='later', series_id='series', season=2026, period_id='5',
                league_id='synthetic', week=5, nfl_weeks_json='[5]', facts_digest='later-facts')
            db.add(later)
            await db.flush()
            assert not await needs_earlier_weeks(db, later)
        else:
            await seed_period_article(db, ident, source, contract=kind == 'period_article')
            assert await needs_earlier_weeks(db, episode) is (kind == 'unproven_article')


def test_an_observation_keeps_what_a_source_said_about_itself_not_the_whole_answer():
    # Mutation: store every raw response and its parsed copy with each observation.
    from app.services.recap_video.collector import source_receipt
    kept = source_receipt({'ok': True, 'source': 'https://example.invalid', 'raw': '[1]', 'data': [1],
                           'provider_timestamp': 'now', 'score_verification': {'points_drift': 'x'}})
    assert set(kept) == {'ok', 'source', 'provider_timestamp', 'score_verification', 'content_digest'}
    assert source_receipt({'ok': False, 'source': 's', 'error': 'timeout'}) == {'ok': False, 'source': 's', 'error': 'timeout'}


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['nothing', 'live_roster', 'bench', 'error'])
async def test_only_a_collection_that_found_something_new_is_stored(maker, tmp_path, monkeypatch, change):
    from sqlalchemy import func, select
    from app.services.recap_video.readiness import EpisodeKey, observe_period
    ident = await ready_article(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        episode = await db.get(RecapEpisode, ident)
        source = json.loads((await db.get(RecapObservation, episode.latest_observation_id)).snapshot_json)
        key = EpisodeKey('series', 2026, '4')
        await observe_period(db, key, source, 9000)
        await observe_period(db, key, source, 12600)
        count = await db.scalar(select(func.count()).select_from(RecapObservation))
        if change == 'live_roster':
            source['participants'][0]['settings'] = {'wins': 9}
        elif change == 'bench':
            source['scores']['4'][0]['players_points']['p3'] = '19.9'
        elif change == 'error':
            source['source_errors'] = ['matchups:4:unavailable']
        await observe_period(db, key, source, 16200)
        stored = await db.scalar(select(func.count()).select_from(RecapObservation)) - count
        assert stored == (1 if change in ('bench', 'error') else 0)
        assert episode.observed_at == 16200
