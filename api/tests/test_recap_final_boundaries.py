"""Synthetic transport only; regression tests for final workflow boundaries."""
import json
import os
import time

import pytest
from sqlalchemy import select

from app.services.generation.store import Held


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch, tmp_path):
    from app.config import Settings
    monkeypatch.setitem(Settings.model_config, 'env_file', None)
    for key in list(os.environ):
        if key.startswith('TRADE_GRADER_'):
            monkeypatch.delenv(key)
    monkeypatch.setenv('TRADE_GRADER_CACHE_DIR', str(tmp_path))
    monkeypatch.setenv('TRADE_GRADER_VIDEOS_ENABLED', 'true')
    monkeypatch.setenv('TRADE_GRADER_ADMIN_EMAILS', 'owner@test.local')
    monkeypatch.setenv('TRADE_GRADER_GENERATION_EXECUTION_EPOCH', 'test-epoch')


@pytest.mark.asyncio
async def test_later_physical_request_consumes_dispatch_month(maker, monkeypatch):
    # Mutation: allocation reservation month hides later physical sends from new-month admission.
    from datetime import datetime
    from app.services.generation.gateway import Gateway
    from app.services.generation import recap_budget as b
    from app.services.generation.recap_models import RecapBudgetAllocation
    from tests.test_recap_budget_ledger import analyst_job, allocation, month
    from tests.test_generation_gateway import REQUEST, BODY, FakeTransport
    clock = lambda s: int(datetime.fromisoformat(s+'+00:00').timestamp())
    first, second = clock('2026-10-31T23:59:00'), clock('2026-11-01T00:01:00')
    monkeypatch.setattr(time, 'time', lambda: first)
    await analyst_job(maker)
    request = {**REQUEST, 'model': 'claude-sonnet-4-6'}
    gateway = Gateway(maker, FakeTransport(body=json.dumps({**BODY, 'model': request['model']})), epoch='test-epoch')
    await gateway.invoke('job', 1, 1, request)
    monkeypatch.setattr(time, 'time', lambda: second)
    await gateway.invoke('job', 1, 2, request)
    async with maker.begin() as db:
        await b.release_unsubmitted(db, 'job', 'test-finished')
        assert (await month(db, second))['known_microusd'] == 105
        rows = (await db.scalars(select(RecapBudgetAllocation))).all()
        assert all(a.created_at == first for a in rows)  # Reservation provenance is retained.
        from app.repositories.app_settings import set_setting
        await set_setting(db, 'llm_monthly_budget_usd', '0.000105')
        with pytest.raises(Held, match='monthly_limit_reached'):
            await b.reserve_plan(db, 'competitor', 'series', 'competing', [allocation(1, category='written')], second)


@pytest.mark.asyncio
async def test_a_finished_preview_renews_its_free_check_after_week_rollover(maker, tmp_path, monkeypatch):
    # Mutation: renewal is hidden once stages exist, or reruns historical new-admission checks.
    from app.services.recap_video import workflow as w
    from app.services.generation.models import LeagueSeason, stamp
    from app.services.generation.recap_models import RecapEpisode, RecapStage
    from tests.test_recap_workflow import seed_media, fence
    real = w.require_media_preflight
    ident, mid = await seed_media(maker, tmp_path, monkeypatch, 'media_check')
    evidence = await w.require_media_preflight(None, ident)
    monkeypatch.setattr(w, 'require_media_preflight', real)
    monkeypatch.setattr(w, 'PREFLIGHT_CONFIG', lambda: {'voice': 'synthetic'})
    async def validate(db, stage, result):
        return evidence
    monkeypatch.setitem(w.RESULT_VALIDATORS, 'preflight', validate)
    async with maker.begin() as db:
        proof = await w.prepare_preflight(db, ident, actor_id='owner', reason='Synthetic initial preflight')
        lease = await w.claim_stage(db, 'worker', {'preflight'}, stamp())
        await w.complete_stage(db, **fence(lease), result={'status': 'ok', 'asset_ids': [], 'report': {}})
        proof.created_at = stamp() - w.PREFLIGHT_MAX_AGE
        (await db.get(RecapEpisode, ident)).lifecycle = 'review'
        (await db.get(RecapStage, mid)).state = 'succeeded'
        (await db.get(LeagueSeason, 'synthetic')).latest_week = 5
        from app.services.generation.recap_models import RecapStandingAuthorization
        db.add(RecapStandingAuthorization(id='standing-renewal', series_id='series', season=2026,
            calibration_id='synthetic-existing', review_ids_json='[]', actor_id='owner'))
    from app.services.recap_video import qualification as q
    async def status(*args): return {'automatic': True, 'standing_id': 'standing-renewal'}
    async def publication(*args): pass  # This test exercises free orchestration; full publication tested separately.
    monkeypatch.setattr(q, 'qualification_status', status)
    monkeypatch.setattr(q, 'advance_qualified_publication', publication)
    await w.advance_media(maker)
    async with maker.begin() as db:
        lease = await w.claim_stage(db, 'worker', {'preflight'}, stamp())
        assert lease
        await w.complete_stage(db, **fence(lease), result={'status': 'ok', 'asset_ids': [], 'report': {}})
        await w._current(db, await db.get(RecapStage, mid), now=stamp())
        assert await w.claim_stage(db, 'worker', {'narrate'}, stamp()) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('mode,paused,calibrated,expected', [
    ('automatic', False, True, 1),
    ('manual', False, True, 0),
    ('disabled', False, True, 0),
    ('automatic', True, True, 0),
    ('automatic', False, False, 0),
])
async def test_weekly_creation_preflight_does_not_require_publication_reviews(
        maker, tmp_path, monkeypatch, mode, paused, calibrated, expected):
    # Mutation: tying free preparation to three publication reviews blocks weekly creation.
    from types import SimpleNamespace
    from app.services.recap_video import workflow as w, qualification as q
    from app.services.generation.models import GenerationPolicy
    from app.services.generation.recap_models import RecapStage, RecapStandingAuthorization
    from tests.test_recap_workflow import seed_media
    ident, _ = await seed_media(maker, tmp_path, monkeypatch)
    monkeypatch.setattr(w, 'PREFLIGHT_CONFIG', lambda: {'voice': 'synthetic'})
    async def calibration(db, series_id, season):
        if not calibrated:
            raise Held('media_calibration_required')
        return SimpleNamespace(id='synthetic-calibration', actor_id='owner')
    monkeypatch.setattr(q, 'calibration', calibration)
    async with maker.begin() as db:
        policy = await db.get(GenerationPolicy, 'app')
        value = json.loads(policy.value_json)
        value['features']['recap_video'].update(mode=mode, paused=paused)
        policy.value_json = json.dumps(value)
    await w.advance_media(maker)
    await w.advance_media(maker)
    async with maker.begin() as db:
        stages = (await db.scalars(select(RecapStage).where(
            RecapStage.episode_id == ident, RecapStage.kind == 'preflight'))).all()
        assert len(stages) == expected
        assert await db.scalar(select(RecapStandingAuthorization)) is None
        assert (await q.qualification_status(db, 'series', 2026))['automatic'] is False


@pytest.mark.asyncio
async def test_complete_video_plan_blocks_script_when_narration_cannot_fit(maker, tmp_path, monkeypatch):
    # Mutation: reserve only script calls, stranding a purchased script without narration allowance.
    from tests.test_recap_video_script import seed
    from tests.test_recap_narration_adapters import qualified
    from tests.test_generation_gateway import REQUEST, BODY, FakeTransport
    from app.services.recap_video import workflow as w, elevenlabs as el
    from app.services.generation.gateway import Gateway
    from app.repositories.app_settings import set_monthly_budget
    from app.services.generation.models import GenerationOperation
    from app.services.generation.store import digest, dump
    from types import SimpleNamespace
    ident, _ = await seed(maker, tmp_path, monkeypatch)
    approval = qualified(monkeypatch)
    approval['rate_snapshot']['microusd_per_character'] = 80
    evidence = await el.validate_preflight(None, SimpleNamespace(episode_id=ident), {'report': approval['metadata']})
    async def preflight(db, episode_id): return evidence
    monkeypatch.setattr(w, 'require_media_preflight', preflight)
    async with maker.begin() as db:
        job = await db.get(GenerationOperation, 'job')
        value = json.loads(job.payload_json)
        value['media_qualification_digest'] = digest(evidence)
        job.payload_json = dump(value)
        await set_monthly_budget(db, 2.5)  # the script fits, the full episode does not
    request = {**REQUEST, 'model': 'claude-sonnet-4-6'}
    transport = FakeTransport(body=json.dumps({**BODY, 'model': request['model']}))
    with pytest.raises(Held, match='monthly_limit_reached'):
        await Gateway(maker, transport, epoch='test-epoch').invoke('job', 1, 1, request)
    assert transport.sends == 0


@pytest.mark.asyncio
async def test_concrete_chunks_atomically_replace_envelope(maker, tmp_path, monkeypatch):
    # Mutation: release on script completion, double reserve chunks, or leave a gap after failed binding.
    from tests.test_recap_video_script import seed
    from tests.test_generation_gateway import REQUEST, BODY, FakeTransport
    from app.services.generation.gateway import Gateway
    from app.services.generation import recap_budget as b
    from app.services.generation.recap_models import RecapBudgetAllocation
    from app.services.recap_video.narration_budget import bind_chunks
    from app.services.recap_video.elevenlabs import qualification, MODEL
    from app.services.generation.recovery import financial_digest
    from app.repositories.app_settings import set_monthly_budget
    from tests.test_recap_budget_ledger import month
    ident, _ = await seed(maker, tmp_path, monkeypatch)
    request = {**REQUEST, 'model': 'claude-sonnet-4-6'}
    await Gateway(maker, FakeTransport(body=json.dumps({**BODY, 'model': request['model']})), epoch='test-epoch').invoke('job', 1, 1, request)
    async with maker.begin() as db:
        await b.release_unsubmitted(db, 'job', 'operation_completed')
        envelope = await db.scalar(select(RecapBudgetAllocation).where(RecapBudgetAllocation.key == 'narration-envelope'))
        assert envelope.outstanding_microusd == 42_000
        approved = await qualification(db, ident)
        req = {'model_id': MODEL, 'inputs': [{'voice_id': approved['config']['voice_id'], 'text': 'A full submitted sentence.'}], 'settings': approved['config']['settings']}
        maximum = len(req['inputs'][0]['text']) * 7
        allocations = [dict(key='chunk', category='video', operation_id='chunk', max_microusd=maximum, rate_snapshot=approved['rate_snapshot'])]
        before = await financial_digest(db)
        await set_monthly_budget(db, 0.000105)
        with pytest.raises(Held, match='monthly_limit_reached'):
            await bind_chunks(db, 'script', 'job', ident, 'series', allocations, [req], int(time.time()))
        await db.refresh(envelope)
        assert envelope.actual_microusd is None and envelope.outstanding_microusd == 42_000
        await set_monthly_budget(db, 50)
        plan = await bind_chunks(db, 'script', 'job', ident, 'series', allocations, [req], int(time.time()))
        assert plan == await bind_chunks(db, 'script', 'job', ident, 'series', allocations, [req], int(time.time()))
        balance = await month(db, int(time.time()))
        assert balance['known_microusd'] == 105 and balance['reserved_microusd'] == maximum
        assert envelope.actual_microusd == 0 and await financial_digest(db) != before
        assert json.loads(envelope.rate_json)['max_submitted_characters'] == 6000


def test_narration_envelope_counts_every_submitted_character_without_truncation():
    # Mutation: count only segment bodies, omit join spaces/tags, or truncate oversized coverage.
    from sleeper_dynasty.engine.recap_narration import narration_chunks
    script = {'opening': 'o'*2000, 'segments': [{'id': 'owner', 'text': 's'*2000}], 'closing': 'c'*2000}
    assert sum(len(c['text']) for c in narration_chunks(script)) == 6000
    script['segments'].append({'id': 'last-owner', 'text': '[angry] x'})
    with pytest.raises(ValueError, match='narration_exceeds_envelope'):
        narration_chunks(script)
    assert script['segments'][-1]['id'] == 'last-owner'


@pytest.mark.asyncio
async def test_unknown_later_dispatch_and_late_receipt_keep_dispatch_month(maker, monkeypatch):
    # Mutation: settlement moves later physical dispatch back to reservation month or forward to receipt month.
    from datetime import datetime
    from app.services.generation.gateway import Gateway
    from app.services.generation.transport import Receipt
    from app.services.generation.models import ProviderAttempt
    from app.services.generation import recap_budget as b
    from tests.test_recap_budget_ledger import analyst_job, month
    from tests.test_generation_gateway import REQUEST, BODY, FakeTransport
    clock = lambda s: int(datetime.fromisoformat(s+'+00:00').timestamp())
    first, sent, received = [clock(value) for value in ('2026-10-31T23:59:00', '2026-11-01T00:01:00', '2026-12-01T00:01:00')]
    monkeypatch.setattr(time, 'time', lambda: first)
    await analyst_job(maker)
    request = {**REQUEST, 'model': 'claude-sonnet-4-6'}
    body = json.dumps({**BODY, 'model': request['model']})
    gateway = Gateway(maker, FakeTransport(body=body), epoch='test-epoch')
    await gateway.invoke('job', 1, 1, request)
    monkeypatch.setattr(time, 'time', lambda: sent)
    gateway.transport = FakeTransport(lost=True)
    with pytest.raises(Held, match='provider_outcome_unknown'):
        await gateway.invoke('job', 1, 2, request)
    async with maker() as db:
        attempt = await db.scalar(select(ProviderAttempt).where(ProviderAttempt.stage == 2))
        attempt_id = attempt.id
        # A lost answer is charged at its ceiling, in the month it was sent.
        balance = await month(db, sent)
        assert balance['reserved_microusd'] > 0 and balance['unknown_count'] == 1
    async with maker.begin() as db:
        await b.release_unsubmitted(db, 'job', 'test-finished')
        assert (await month(db, received))['carry_forward_microusd'] == 0
    monkeypatch.setattr(time, 'time', lambda: received)
    await gateway.record_receipt(attempt_id, Receipt(200, body, {}))
    async with maker() as db:
        for when, expected in ((sent, 105), (received, 0)):
            assert (await month(db, when))['known_microusd'] == expected


@pytest.mark.asyncio
async def test_media_cancellation_releases_envelope_but_retains_unknown_send(maker, tmp_path, monkeypatch):
    # Mutation: cancel releases paid unknown exposure or leaves never-submitted narration reserved forever.
    from tests.test_recap_video_script import seed
    from tests.test_generation_gateway import REQUEST, FakeTransport
    from app.services.generation.gateway import Gateway
    from app.services.generation.recap_models import RecapBudgetAllocation
    from app.services.recap_video.workflow import cancel_media
    ident, _ = await seed(maker, tmp_path, monkeypatch)
    with pytest.raises(Held, match='provider_outcome_unknown'):
        await Gateway(maker, FakeTransport(lost=True), epoch='test-epoch').invoke('job', 1, 1, {**REQUEST, 'model': 'claude-sonnet-4-6'})
    async with maker.begin() as db:
        await cancel_media(db, ident, 'owner', 'Cancel unused continuation')
        allocations = (await db.scalars(select(RecapBudgetAllocation))).all()
        assert next(a for a in allocations if a.key == 'narration-envelope').actual_microusd == 0
        paid = next(a for a in allocations if a.attempt_id)
        assert paid.actual_microusd is None and paid.outstanding_microusd == paid.max_microusd
