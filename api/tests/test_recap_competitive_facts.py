"""Period evidence must not drift when next week's live roster changes."""
import copy
import json

import pytest

from app.services.generation.recap_models import RecapEpisode, RecapObservation
from app.services.recap_video.readiness import competitive_digest
from tests.test_recap_publication import ready_article
from tests.test_recap_readiness import snapshot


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


def test_generation_source_omits_live_stats_but_retains_period_lineups():
    # Mutation: fix hash but still feed future cumulative stats/lineups to the writer.
    from app.services.recap_video.collector import source_facts
    source = live_change(snapshot())
    facts = source_facts(source)
    assert 'settings' not in facts['participants'][0]
    assert 'starters' not in facts['participants'][0]
    assert facts['scores'] == source['scores']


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
