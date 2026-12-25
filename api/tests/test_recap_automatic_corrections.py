import copy
import json

import pytest
from sqlalchemy import select

from app.services.generation.store import digest, dump, Held

from tests.test_recap_readiness import snapshot


def test_the_writer_is_not_given_unused_bench_scores():
    # Mutation: let raw unused bench scores enter writer/reviewer dependencies.
    from app.services.recap_video.collector import edition_from_snapshot
    from sleeper_dynasty.llm.recap_packet import ArchivedPacket, editorial_facts
    original = snapshot()
    original['pairings'][0].update(scores=['100.0100', '100.0100'], winner=None,
                                  source_id='matchup:1', result='tie')
    edition = edition_from_snapshot(original, generated_at=5000)
    packet = editorial_facts(ArchivedPacket(edition['facts']))
    assert edition['facts']['text_contract'] == 'period-text-v1'
    assert 'p3' not in packet['source_snapshot']['scores']['4'][0]['players_points']
    assert 'p3' in edition['facts']['source_snapshot']['scores']['4'][0]['players_points']


async def published(maker, tmp_path, monkeypatch):
    from tests.test_recap_publication import ready_article
    from app.services.analyst_store import AnalystEdition, AnalystStore
    from app.services.generation.models import ContentArtifact, GenerationOperation, GenerationPolicy, ProviderAttempt
    from app.services.generation.recap_models import RecapEpisode
    # The seeded article comes from the video tests. Videos are off otherwise.
    monkeypatch.setenv('TRADE_GRADER_VIDEOS_ENABLED', 'true')
    ident = await ready_article(maker, tmp_path, monkeypatch)
    monkeypatch.setenv('TRADE_GRADER_VIDEOS_ENABLED', 'false')
    async with maker.begin() as db:
        artifact = await db.get(ContentArtifact, 'article')
        edition = AnalystEdition.model_validate_json(artifact.payload_json).model_dump()
        artifact.payload_json, artifact.digest = dump(edition), digest(edition)
        AnalystStore(tmp_path).edition_path('synthetic', 2026, 4).unlink()
        AnalystStore(tmp_path).save('synthetic', edition)
        artifact.operation_id = 'original'
        episode = await db.get(RecapEpisode, ident)
        episode.article_digest = artifact.digest
        episode.stable_since, episode.observed_at = 1000, 4600
        policy = await db.get(GenerationPolicy, 'app')
        settings = json.loads(policy.value_json)
        settings['features']['analyst']['mode'] = 'automatic'
        settings['features']['recap_video']['mode'] = 'automatic'
        policy.value_json = dump(settings)
        db.add(GenerationOperation(id='original', kind='generation', feature='analyst',
            league_id='synthetic', series_id='series', subject=artifact.subject,
            state='succeeded', artifact_id=artifact.id, calls=2, max_calls=6, epoch='test-epoch',
            payload_json=dump({'edition': edition, 'season': 2026, 'week': 4}), actor_id='owner'))
        for stage in (1, 2):
            body = {'content': [] if stage == 1 else [{'type': 'tool_use', 'name': 'submit_recap_review', 'input': {'approved': True}}]}
            db.add(ProviderAttempt(id=f'original-{stage}', operation_id='original', stage=stage,
                generation=1, request_digest=digest({}), request_json='{}', model='saved', status_code=200,
                state='received', usage_state='known', cost_microusd=10, settled_at=4600, receipt_json=dump({'status':200, 'body': body})))
    return ident


@pytest.mark.asyncio
async def test_a_bench_change_does_nothing(maker, tmp_path, monkeypatch):
    # Mutation: media correction continues to remove unaffected text.
    from app.routes.analyst import analyst_archive
    from app.services.generation.recap_models import RecapEpisode, RecapObservation
    from app.services.recap_video.readiness import observe_period, EpisodeKey
    ident = await published(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        episode = await db.get(RecapEpisode, ident)
        original = json.loads((await db.get(RecapObservation, episode.latest_observation_id)).snapshot_json)
        original['scores']['4'][0]['players_points']['p3'] = '19.9'
        await observe_period(db, EpisodeKey('series', 2026, '4'), original, 9000)
        assert len((await analyst_archive('synthetic', db))['editions']) == 1


async def changed_source(db, ident, points='101.01'):
    from app.services.generation.recap_models import RecapEpisode, RecapObservation
    from app.services.recap_video.periods import build_participants
    episode = await db.get(RecapEpisode, ident)
    source = json.loads((await db.get(RecapObservation, episode.latest_observation_id)).snapshot_json)
    source['scores']['4'][0]['points'] = points
    source.update(build_participants(source['participants'], source['scores'], source['bracket'], source))
    return source


class ReviewedTransport:
    def __init__(self):
        self.requests = []
        self.after_first = None

    async def send(self, request):
        from tests.test_generation_gateway import BODY
        from app.services.generation.transport import Receipt
        self.requests.append(request)
        if len(self.requests) == 1 and self.after_first:
            await self.after_first()
        review = request.get('tool_choice', {}).get('name') == 'submit_recap_review'
        content = ([{'type': 'tool_use', 'id': 'review', 'name': 'submit_recap_review',
                     'input': {'approved': True, 'checks': []}}] if review else
                   [{'type': 'text', 'text': '## owner-1 vs owner-2\n\nThe corrected result is in.'}])
        body = {**BODY, 'model': request['model'], 'content': content,
                'stop_reason': 'tool_use' if review else 'end_turn'}
        return Receipt(200, json.dumps(body), {'request-id': f'fake-{len(self.requests)}'})


async def run_correction(maker, tmp_path, transport, *, project=True):
    from app.services.generation.worker import automatic_candidates
    from app.services.generation.commands import authorize_candidate
    from app.services.generation.models import stamp
    from app.services.generation.features import generate
    from app.services.generation.gateway import Gateway
    from app.services.generation.artifacts import save_artifact
    from app.services.generation.publication import drain
    async with maker.begin() as db:
        candidates = await automatic_candidates(db)
        assert len(candidates) == 1
        candidate, key = candidates[0]
        job = await authorize_candidate(db, candidate.key, actor_id='owner', actor_kind='scheduler',
                                        reason='Automatic correction', authorization_key=key)
        job.state, job.lease_until = 'running', stamp() + 600
    result = await generate(job, Gateway(maker, transport, epoch='test-epoch'))
    async with maker.begin() as db:
        await save_artifact(db, job.id, job.generation, result)
    if project:
        await drain(maker, tmp_path)
    return job.id


@pytest.mark.asyncio
@pytest.mark.parametrize('gate', ['paused', 'budget', 'source_changed'])
async def test_correction_dispatch_gates_make_zero_provider_calls(maker, tmp_path, monkeypatch, gate):
    from app.services.recap_video.readiness import observe_period, EpisodeKey
    from app.services.generation.worker import automatic_candidates
    from app.services.generation.commands import authorize_candidate
    from app.repositories.app_settings import set_monthly_budget
    from app.services.generation.models import GenerationPolicy, stamp
    from app.services.generation.features import generate
    from app.services.generation.gateway import Gateway
    ident = await published(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        source = await changed_source(db, ident, '102')
        await observe_period(db, EpisodeKey('series', 2026, '4'), source, 9000)
        await observe_period(db, EpisodeKey('series', 2026, '4'), source, 12600)
        candidate, key = (await automatic_candidates(db))[0]
        job = await authorize_candidate(db, candidate.key, actor_id='owner', actor_kind='scheduler',
                                        reason='Automatic correction', authorization_key=key)
        job.state, job.lease_until = 'running', stamp() + 600
        if gate == 'paused':
            row = await db.get(GenerationPolicy, 'app')
            policy = json.loads(row.value_json)
            policy['paused'] = True
            row.value_json = dump(policy)
        elif gate == 'budget':
            await set_monthly_budget(db, 0.000001)
        else:
            source = await changed_source(db, ident, '99')  # the other side wins now
            await observe_period(db, EpisodeKey('series', 2026, '4'), source, 14000)
    transport = ReviewedTransport()
    with pytest.raises(Held):
        await generate(job, Gateway(maker, transport, epoch='test-epoch'))
    assert transport.requests == []


@pytest.mark.asyncio
async def test_a_source_outage_while_writing_does_not_stop_the_recap(maker, tmp_path, monkeypatch):
    from app.services.generation.worker import Worker, automatic_candidates
    from app.services.generation.commands import authorize_candidate
    from app.services.generation.models import GenerationOperation
    from app.services.recap_video.readiness import observe_period, EpisodeKey
    from app.services.generation.publication import drain
    from app.routes.analyst import analyst_archive
    ident = await published(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        source = await changed_source(db, ident, '102')
        await observe_period(db, EpisodeKey('series', 2026, '4'), source, 9000)
        await observe_period(db, EpisodeKey('series', 2026, '4'), source, 12600)
        candidate, key = (await automatic_candidates(db))[0]
        await authorize_candidate(db, candidate.key, actor_id='owner', actor_kind='scheduler',
                                  reason='Automatic correction', authorization_key=key)
    async def outage():
        broken = copy.deepcopy(source)
        broken['observed_games'] = []
        async with maker.begin() as db:
            await observe_period(db, EpisodeKey('series', 2026, '4'), broken, 14000)
    transport = ReviewedTransport()
    transport.after_first = outage
    worker = Worker(maker, tmp_path, transport=transport, epoch='test-epoch')
    assert await worker.tick()
    async with maker() as db:
        job = await db.scalar(select(GenerationOperation).where(GenerationOperation.id != 'original',
            GenerationOperation.feature == 'analyst'))
        assert job.state == 'succeeded' and job.calls == 2
    await drain(maker, tmp_path)
    async with maker() as db:
        assert len((await analyst_archive('synthetic', db))['editions']) == 1
    assert len(transport.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['bench', 'outage'])
async def test_transient_source_after_save_keeps_projection_replayable(maker, tmp_path, monkeypatch, change):
    from app.routes.analyst import analyst_archive
    from app.services.recap_video.readiness import observe_period, EpisodeKey
    from app.services.generation.publication import drain
    from app.services.generation.models import GenerationOperation, GenerationOutbox
    ident = await published(maker, tmp_path, monkeypatch)
    transport = ReviewedTransport()
    async with maker.begin() as db:
        source = await changed_source(db, ident, '102')
        await observe_period(db, EpisodeKey('series', 2026, '4'), source, 9000)
        await observe_period(db, EpisodeKey('series', 2026, '4'), source, 12600)
    operation = await run_correction(maker, tmp_path, transport, project=False)
    transient = copy.deepcopy(source)
    if change == 'bench':
        transient['scores']['4'][0]['players_points']['p3'] = '23'
    else:
        transient['observed_games'] = []
    async with maker.begin() as db:
        await observe_period(db, EpisodeKey('series', 2026, '4'), transient, 14000)
    await drain(maker, tmp_path)
    async with maker.begin() as db:
        job = await db.get(GenerationOperation, operation)
        outbox = await db.scalar(select(GenerationOutbox).where(GenerationOutbox.key == 'artifact:' + job.artifact_id))
        assert outbox.error == ''
        await observe_period(db, EpisodeKey('series', 2026, '4'), source, 15000)
        await observe_period(db, EpisodeKey('series', 2026, '4'), source, 18600)
    await drain(maker, tmp_path)
    async with maker() as db:
        assert len((await analyst_archive('synthetic', db))['editions']) == 1
    assert len(transport.requests) == 2


@pytest.mark.asyncio
async def test_source_outage_does_not_erase_last_proved_text(maker, tmp_path, monkeypatch):
    from app.routes.analyst import analyst_archive
    from app.services.recap_video.readiness import observe_period, EpisodeKey
    ident = await published(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        source = await changed_source(db, ident, '100.0100')
        source['scores']['4'][0]['players_points']['p3'] = '19'
        await observe_period(db, EpisodeKey('series', 2026, '4'), source, 9000)
        source['observed_games'] = []
        await observe_period(db, EpisodeKey('series', 2026, '4'), source, 10000)
        assert len((await analyst_archive('synthetic', db))['editions']) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('mid_draft', ['winner', 'bench'])
async def test_full_week_from_unfinished_games_to_next_week(maker, tmp_path, monkeypatch, mid_draft):
    from tests.test_generation_gateway import seed_job
    from app.services.generation.models import GenerationOperation, GenerationPolicy, LeagueSeason
    from app.services.generation.policy import Policy
    from app.services.generation.recap_models import RecapPublicationControl
    from app.services.analyst_store import AnalystStore
    from app.services.recap_video.collector import edition_from_snapshot
    from app.services.recap_video.periods import build_participants
    from app.services.recap_video.readiness import observe_period, EpisodeKey
    from app.services.generation.planner import collect_analyst
    from app.routes.analyst import analyst_archive
    await seed_job(maker)
    monkeypatch.setenv('TRADE_GRADER_ADMIN_EMAILS', 'owner@test.local')
    monkeypatch.setenv('TRADE_GRADER_CACHE_DIR', str(tmp_path))
    monkeypatch.setenv('TRADE_GRADER_RECAP_PUBLICATION_MODE', 'database')
    monkeypatch.setenv('TRADE_GRADER_RECAP_SERVING_EPOCH', 'test-serving')
    monkeypatch.setenv('TRADE_GRADER_GENERATION_EXECUTION_EPOCH', 'test-epoch')
    async with maker.begin() as db:
        (await db.get(GenerationOperation, 'job')).state = 'cancelled'
        policy = Policy(paused=False)
        for feature in ('analyst', 'recap_video'):
            policy.features[feature].mode = 'automatic'
        (await db.get(GenerationPolicy, 'app')).value_json = dump(policy.model_dump())
        db.add(RecapPublicationControl(id='global', epoch='test-serving', reconciliation_digest='test', quarantined=False))
    transport = ReviewedTransport()
    for week in (4, 5):
        source = snapshot()
        source.update(week=week, period_id=str(week), nfl_weeks=[week], current_period_id=str(week))
        source['scores'] = {str(week): source['scores']['4']}
        source['starters'] = {str(week): source['starters']['4']}
        source.update(build_participants(source['participants'], source['scores'], source['bracket'], source))
        async with maker.begin() as db:
            (await db.get(LeagueSeason, 'synthetic')).latest_week = week
            unfinished = copy.deepcopy(source)
            unfinished['observed_games'][0]['completed'] = False
            unfinished['observed_games'][0]['status'] = 'STATUS_IN_PROGRESS'
            await observe_period(db, EpisodeKey('series', 2026, str(week)), unfinished, week * 10000)
            assert len((await analyst_archive('synthetic', db))['editions']) == week - 4
            await observe_period(db, EpisodeKey('series', 2026, str(week)), source, week * 10000 + 1000)
            await observe_period(db, EpisodeKey('series', 2026, str(week)), source, week * 10000 + 4600)
            AnalystStore(tmp_path).save('synthetic', edition_from_snapshot(source, generated_at=week * 10000 + 4600))
            await collect_analyst(db, 'synthetic', 'series', tmp_path)
        if week == 4:
            async def correct_during_draft():
                if mid_draft == 'winner':
                    source['scores']['4'][0]['points'] = '103'
                else:
                    source['scores']['4'][0]['players_points']['p3'] = '21'
                source.update(build_participants(source['participants'], source['scores'], source['bracket'], source))
                async with maker.begin() as db:
                    await observe_period(db, EpisodeKey('series', 2026, '4'), source, 45000)
            transport.after_first = correct_during_draft
        await run_correction(maker, tmp_path, transport)
        async with maker() as db:
            assert len((await analyst_archive('synthetic', db))['editions']) == week - 3
        if week == 4 and mid_draft == 'winner':
            # The finished recap goes up, then is written again for the new winner.
            async with maker.begin() as db:
                await observe_period(db, EpisodeKey('series', 2026, '4'), source, 48601)
            await run_correction(maker, tmp_path, transport)
            async with maker() as db:
                assert [e['revision'] for e in (await analyst_archive('synthetic', db))['editions']] == [3]
    assert len(transport.requests) == (4 if mid_draft == 'bench' else 6)
    async with maker.begin() as db:
        from app.services.generation.recap_budget import episode_identity
        older = await changed_source(db, episode_identity('series', 2026, '4'), '90')
        await observe_period(db, EpisodeKey('series', 2026, '4'), older, 60000)
        assert [e['week'] for e in (await analyst_archive('synthetic', db))['editions']] == [5, 4]


async def observe_twice(maker, ident, points, at, *, side=0):
    from app.services.recap_video.readiness import observe_period, EpisodeKey
    async with maker.begin() as db:
        source = await changed_source(db, ident, points)
        for seen in (at, at + 3600):
            await observe_period(db, EpisodeKey('series', 2026, '4'), source, seen)


async def readable(maker):
    from app.routes.analyst import analyst_archive
    async with maker() as db:
        return (await analyst_archive('synthetic', db))['editions']


@pytest.mark.asyncio
async def test_a_corrected_score_with_the_same_winner_leaves_the_recap_alone(maker, tmp_path, monkeypatch):
    # Mutation: hide the recap, or pay to write it again, for a few tenths of a point.
    from app.services.generation.models import ContentArtifact
    from app.services.generation.worker import automatic_candidates
    ident = await published(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        artifact = await db.get(ContentArtifact, 'article')
        edition = json.loads(artifact.payload_json)
        edition['facts']['source_snapshot'] = await changed_source(db, ident, '101.01')
        artifact.payload_json, artifact.digest = dump(edition), digest(edition)
    before = await readable(maker)
    await observe_twice(maker, ident, '104.55', 9000)
    assert await readable(maker) == before and len(before) == 1
    async with maker() as db:
        assert not await automatic_candidates(db)


@pytest.mark.asyncio
async def test_a_changed_winner_is_written_again_once_and_the_old_recap_stays_up_meanwhile(maker, tmp_path, monkeypatch):
    # Mutation: hide the old text while the new one is written, rewrite on an
    # unsettled score, or rewrite again after every later correction.
    from app.services.generation.models import LeagueSeason
    from app.services.generation.worker import automatic_candidates
    from app.services.recap_video.readiness import observe_period, EpisodeKey
    ident = await published(maker, tmp_path, monkeypatch)
    before = await readable(maker)
    async with maker.begin() as db:
        source = await changed_source(db, ident, '102')
        await observe_period(db, EpisodeKey('series', 2026, '4'), source, 9000)
        assert not await automatic_candidates(db)  # one sighting is not settled
        await observe_period(db, EpisodeKey('series', 2026, '4'), source, 12600)
        assert len(await automatic_candidates(db)) == 1
        (await db.get(LeagueSeason, 'synthetic')).latest_week = 5  # the week after does not cancel it
    assert await readable(maker) == before
    transport = ReviewedTransport()
    await run_correction(maker, tmp_path, transport)
    after = await readable(maker)
    assert len(after) == 1 and after[0]['revision'] == 2 and after[0]['correction_note']
    assert len(transport.requests) == 2
    assert all('"p3"' not in json.dumps(request) for request in transport.requests)
    await observe_twice(maker, ident, '90', 30000)  # the winner flips again
    assert await readable(maker) == after
    async with maker() as db:
        assert not await automatic_candidates(db)


@pytest.mark.asyncio
async def test_a_recap_from_before_a_restore_is_still_readable(maker, tmp_path, monkeypatch):
    # Mutation: tie reading a recap to the machine that wrote it.
    from app.services.generation.models import GenerationOperation
    await published(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        (await db.get(GenerationOperation, 'original')).epoch = 'old-restored-epoch'
    monkeypatch.setenv('TRADE_GRADER_GENERATION_EXECUTION_EPOCH', 'new-external-epoch')
    assert len(await readable(maker)) == 1


@pytest.mark.asyncio
async def test_a_shared_link_stays_up_after_a_correction_and_a_withdrawn_one_stays_down(maker, tmp_path, monkeypatch):
    # Mutation: withdraw the link on every correction, or bring back what the owner took down.
    from app.services.generation.recap_models import RecapPublication
    from app.services.recap_video import publication as p
    ident = await published(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        share = await p.change_share(db, enabled=True, actor_id='member', league_id='synthetic', season=2026, week=4)
    await observe_twice(maker, ident, '102', 9000)
    async with maker.begin() as db:
        assert (await p.authorize_public_read(db, share['token'], None, 0))['article']['markdown']
        (await db.get(RecapPublication, ident)).withdrawn = True
    await observe_twice(maker, ident, '103', 20000)
    assert await readable(maker) == []
