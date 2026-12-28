import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from app.services.generation.recap_models import RecapStage
from app.services.generation.store import Conflict, dump


def test_reconciliation_cadence_uses_release_week_friday_in_denver():
    # Mutation: continue 15-minute checks forever or use UTC Friday boundary.
    from app.services.recap_video.periods import next_reconciliation
    def ts(value):
        return int(datetime.fromisoformat(value).replace(tzinfo=ZoneInfo('America/Denver')).timestamp())
    release = ts('2026-10-06T08:00:00')
    friday = ts('2026-10-09T23:59:00')
    saturday = ts('2026-10-10T00:00:00')
    assert next_reconciliation(release, friday) == friday + 900
    assert next_reconciliation(release, saturday) == saturday + 86400


@pytest.mark.asyncio
async def test_speech_recovery_preserves_paid_and_old_evidence_and_fences_lease(maker, tmp_path, monkeypatch):
    # Mutation: overwrite held transcript, resubmit paid narration, or preserve old lease.
    from tests.test_recap_speech_reviews import reviewed_artifact, approve
    from app.services.recap_video.corrections import resume_free
    ident, speech_id = await reviewed_artifact(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        await approve(db)
        speech = await db.get(RecapStage, speech_id)
        speech.state, speech.reason, speech.result_json = 'held', 'input_revision_required', dump({'transcript':'original'})
        speech.generation = 7
        paid = await db.scalar(select(RecapStage).where(RecapStage.kind == 'narrate'))
        paid_before = (paid.id, paid.generation, paid.state, paid.result_json)
    async with maker.begin() as db:
        result = await resume_free(db, ident, stage_id=speech_id, expected_generation=7,
            actor_id='owner', reason='Reviewed spelling; preserve original narration')
        assert result['generation'] == 8
        speech = await db.get(RecapStage, speech_id)
        assert json.loads(speech.input_json)['speech_review']['aliases'] == {'avery':['averie']}
        assert speech.state == 'queued' and not speech.lease_until
        paid = await db.scalar(select(RecapStage).where(RecapStage.kind == 'narrate'))
        assert (paid.id, paid.generation, paid.state, paid.result_json) == paid_before
        from app.services.generation.recap_models import RecapRecovery
        saved = (await db.scalars(select(RecapRecovery))).all()
        assert json.loads(saved[0].before_json)['result_json'] == dump({'transcript':'original'})
        with pytest.raises(Conflict):
            await resume_free(db, ident, stage_id=speech_id, expected_generation=7, actor_id='owner', reason='stale')


@pytest.mark.asyncio
async def test_failed_free_validation_persists_exact_evidence_without_paid_retake(maker,tmp_path,monkeypatch):
    # Mutation: roll back failed measurements, leaving a running lease and no actionable explanation.
    from tests.test_recap_workflow import seed_media, fence
    from app.services.recap_video import workflow
    from app.services.generation.models import stamp
    from app.services.generation.store import Held
    _,target=await seed_media(maker,tmp_path,monkeypatch,'render')
    async def reject(db,stage,result):
        stage.evidence_json=dump({'issues':['scene_timing_ambiguous']})
        raise Held('render_script_mapping_ambiguous')
    monkeypatch.setitem(workflow.RESULT_VALIDATORS,'render',reject)
    async with maker.begin() as db:
        lease=await workflow.claim_stage(db,'renderer',{'render'},stamp())
        result={'status':'ok','asset_ids':[],'report':{'timing':'ambiguous'}}
        assert (await workflow.complete_stage(db,**fence(lease),result=result))['state']=='held'
    async with maker() as db:
        row=await db.get(RecapStage,target)
        assert row.reason=='render_script_mapping_ambiguous' and json.loads(row.result_json)==result
        assert json.loads(row.evidence_json)['issues']==['scene_timing_ambiguous']


@pytest.mark.asyncio
@pytest.mark.parametrize('corrupt',[False,True])
async def test_recovered_audio_resumes_only_free_descendants_with_unknown_money_retained(maker,tmp_path,monkeypatch,corrupt):
    # Mutation: use receipt alone as content approval, lose reservation, or submit narration again.
    import hashlib
    from app.services.recap_video import workflow
    from app.services.generation.models import stamp
    from app.services.generation.recap_models import RecapProviderAttempt,RecapBudgetAllocation,RecapStage
    from app.services.recap_video.recovery import recovered_audio_plan,adopt_recovered_audio
    from app.services.generation.recap_models import RecapAsset
    from tests.test_recap_workflow import seed_media,fence
    ident,_=await seed_media(maker,tmp_path,monkeypatch,'narrate')
    async with maker.begin() as db:
        lease=await workflow.claim_stage(db,'worker',{'narrate'},stamp())
        sent=await workflow.authorize_dispatch(db,**fence(lease),worker_id='worker')
        attempt=await db.get(RecapProviderAttempt,sent['attempt_id'])
        identity={'request_id':'synthetic-request','history_item_id':'synthetic-history'}
        await workflow.persist_identity(db,attempt.id,identity,worker_id='worker')
        attempt.state='unknown'
        stage=await db.get(RecapStage,attempt.stage_id)
        stage.state='held'
        asset=RecapAsset(stage_id=stage.id,generation=attempt.generation,storage_key='recovered',digest=hashlib.sha256(b'audio').hexdigest(),size=5,media_type='audio/mpeg')
        db.add(asset);await db.flush()
        attempt.recovery_receipt_json=dump({'request_digest':attempt.request_digest,'identity':identity,'outcome':'recovered',
            'audio_sha256':asset.digest,'audio_size':5,'asset':{'asset_id':asset.id,'digest':asset.digest,'size':5}})
        allocations=(await db.scalars(select(RecapBudgetAllocation))).all()
        before=[(a.id,a.outstanding_microusd) for a in allocations]
    from app.services.recap_video import storage
    class Store:
        def read_range(self,*args):return b'wrong' if corrupt else b'audio'
    monkeypatch.setattr(storage,'configured_store',lambda:Store())
    if corrupt:
        from app.services.generation.store import Held
        async with maker.begin() as db:
            with pytest.raises(Held,match='recovered_audio_hash_mismatch'):
                await recovered_audio_plan(db,ident,verify_bytes=True)
            assert (await db.get(RecapStage,lease['stage_id'])).state=='held'
        return
    async with maker.begin() as db:
        await adopt_recovered_audio(db,ident,await recovered_audio_plan(db,ident,verify_bytes=True),actor_id='owner',reason='Review exact recovered audio')
        assert (await db.get(RecapProviderAttempt,sent['attempt_id'])).cost_microusd is None
        assert [(a.id,a.outstanding_microusd) for a in (await db.scalars(select(RecapBudgetAllocation))).all()]==before
        assert (await db.get(RecapStage,lease['stage_id'])).state=='succeeded'
        assert await workflow.claim_stage(db,'worker',{'narrate'},stamp()) is None
        speech=await workflow.claim_stage(db,'worker',{'speech_check'},stamp())
        assert speech and speech['allowed_assets']==[asset.id]


@pytest.mark.asyncio
async def test_a_stopped_render_is_tried_again_twice_for_each_worker_version(maker,tmp_path,monkeypatch):
    # Mutation: wait for a person, retry forever, touch the narrator, or ignore a fixed worker.
    from tests.test_recap_workflow import seed_media
    from app.services.generation.recap_models import RecapRecovery
    from app.services.recap_video import corrections
    _,target=await seed_media(maker,tmp_path,monkeypatch,'render')
    async def stop():
        async with maker.begin() as db:
            row=await db.get(RecapStage,target)
            row.state,row.reason,row.result_json='held','input_revision_required',dump({'report':{'issues':['process_timeout']}})
    async def state():
        await corrections.retry_stopped_media(maker)
        async with maker() as db: return (await db.get(RecapStage,target)).state
    async with maker() as db:
        paid={r.id:(r.state,r.generation) for r in (await db.scalars(select(RecapStage).where(RecapStage.kind=='narrate'))).all()}
    monkeypatch.setattr(corrections,'worker_code',lambda:'one')
    from app.services.generation.models import stamp
    now=stamp(); clock=[now]
    monkeypatch.setattr(corrections,'stamp',lambda:clock[0])
    seen=[]
    for later in (0,60,1000,3000):  # The second try waits until the worker has the new code.
        clock[0]=now+later
        await stop(); seen.append(await state())
    assert seen==['queued','held','queued','held']
    monkeypatch.setattr(corrections,'worker_code',lambda:'two')
    assert await state()=='queued'
    async with maker() as db:
        rows=(await db.scalars(select(RecapRecovery).where(RecapRecovery.stage_id==target))).all()
        assert len(rows)==3 and all('process_timeout' in r.before_json for r in rows)
        assert paid=={r.id:(r.state,r.generation) for r in (await db.scalars(select(RecapStage).where(RecapStage.kind=='narrate'))).all()}
