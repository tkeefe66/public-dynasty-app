"""Settle exact saved speech evidence, by the app or by an administrator; never TTS."""
import asyncio
import hashlib
import json
import logging
import uuid
from sqlalchemy import and_,or_,select
from app.services.generation.models import stamp
from app.services.generation.recap_models import RecapAsset,RecapRecovery,RecapStage
from app.services.generation.store import Held,digest,dump,lock_control
from app.services.recap_video.qualification import require_admin_actor
from app.services.recap_video.speech_match import VERIFIER

log=logging.getLogger(__name__)
AUTOMATIC='automatic_speech_match'
# Named after the matcher, so a better one looks again at what an older one refused.
NOT_SETTLED='speech_not_settled:'+VERIFIER
WAITING=('input_revision_required','speech_verification_failed')


async def binding(db,stage,*,allow_fenced=False):
    result=json.loads(stage.result_json)
    identity=result['report']['transcript_asset_id']
    asset=await db.get(RecapAsset,identity)
    allowed={stage.generation}
    if allow_fenced and stage.state=='held': allowed.add(stage.generation-1)
    if not asset or asset.stage_id!=stage.id or asset.generation not in allowed:
        raise Held('listening_transcript_changed')
    audio=[]
    for ident in result['report']['audio_asset_ids']:
        item=await db.get(RecapAsset,ident)
        if not item: raise Held('listening_audio_missing')
        audio.append([item.id,item.digest,item.size,item.stage_id,item.generation])
    return dict(stage_id=stage.id,generation=stage.generation,input_digest=stage.input_digest,
        script_id=stage.script_id,transcript=[asset.id,asset.digest,asset.size],audio=audio)


async def approved_review(db,stage):
    rows=(await db.scalars(select(RecapRecovery).where(RecapRecovery.stage_id==stage.id,
        RecapRecovery.action.in_(('human_listening_approved',AUTOMATIC))))).all()
    if not rows: return None
    if len(rows)!=1: raise Held('listening_review_ambiguous')
    row=rows[0]
    if row.action!=AUTOMATIC: await require_admin_actor(db,row.actor_id)
    proof=json.loads(row.before_json)
    if proof['binding']!=await binding(db,stage): raise Held('listening_recording_changed')
    if proof['review'] is None: return None  # Settled with nothing left to accept.
    evidence=json.loads(stage.evidence_json)
    if evidence.get('listening_review_digest') and evidence['listening_review_digest']!=digest(proof['review']):
        raise Held('listening_review_changed')
    return proof['review']


async def approve_listening(db,*,stage_id,expected_binding_digest,review,actor_id,reason):
    from app.services.recap_video.workflow import _current
    from app.services.recap_video.elevenlabs import validate_speech
    from app.services.recap_video.rendering import read
    from media.reviewed_speech import review_speech
    await require_admin_actor(db,actor_id)
    stage=await db.get(RecapStage,stage_id)
    if not stage or stage.kind!='speech_check' or stage.state!='held' or not reason.strip():
        raise Held('listening_held_speech_required')
    current=await binding(db,stage,allow_fenced=True)
    if digest(current)!=expected_binding_digest: raise Held('listening_recording_changed')
    asset,data=await read(db,current['transcript'][0])
    inputs=json.loads(stage.input_json)
    try: review_speech(inputs['script'],json.loads(data),aliases=inputs['speech_review']['aliases'],review=review)
    except ValueError as exc: raise Held(str(exc)) from None
    await lock_control(db)
    await _current(db,stage,now=stamp())
    if current!=await binding(db,stage,allow_fenced=True) or stage.state!='held': raise Held('listening_recording_changed')
    if await approved_review(db,stage) is not None: raise Held('listening_already_reviewed')
    original_result=json.loads(stage.result_json)
    original_evidence=json.loads(stage.evidence_json)
    if asset.generation!=stage.generation:
        from app.services.recap_video.storage import configured_store
        identity=str(uuid.uuid4());key=str(uuid.uuid4())
        await asyncio.to_thread(configured_store().put_verified,key,data,asset.digest)
        adopted=RecapAsset(id=identity,stage_id=stage.id,generation=stage.generation,
            digest=asset.digest,size=asset.size,media_type=asset.media_type,storage_key=key)
        db.add(adopted);await db.flush()
        result=json.loads(stage.result_json)
        result['asset_ids']=[identity];result['report']['transcript_asset_id']=identity
        stage.result_json=dump(result)
    row=RecapRecovery(episode_id=stage.episode_id,stage_id=stage.id,action='human_listening_approved',
        actor_id=actor_id,reason=reason,before_json=dump(dict(binding=await binding(db,stage),review=review,
            original_binding=current,original_result=original_result,original_evidence=original_evidence)))
    db.add(row);await db.flush()
    result=json.loads(stage.result_json)
    await validate_speech(db,stage,result)
    result['status']='ok';result['report']['issues']=[]
    stage.result_json=dump(result);stage.state='succeeded';stage.reason='';stage.lease_until=0
    return dict(review_id=row.id,stage_id=stage.id,state=stage.state,new_provider_calls=0)


async def review_kind(db,stage):
    """Never record the app's own match as a person having listened."""
    return VERIFIER if await db.scalar(select(RecapRecovery.id).where(RecapRecovery.stage_id==stage.id,
        RecapRecovery.action==AUTOMATIC).limit(1)) else None


async def _settle(db,ident):
    from app.services.recap_video.elevenlabs import validate_speech
    from app.services.recap_video.rendering import read
    from app.services.recap_video.speech_match import confidence_review,settle
    from app.services.recap_video.storage import configured_store
    from app.services.recap_video.workflow import _current
    stage=await db.get(RecapStage,ident)
    before=await binding(db,stage,allow_fenced=True)
    asset,data=await read(db,before['transcript'][0])
    inputs=json.loads(stage.input_json)
    transcript,differences=await asyncio.to_thread(settle,inputs['script'],json.loads(data),
        names=[o['name'] for o in inputs['claims']['owners']])
    review=confidence_review(inputs['script'],transcript)
    await lock_control(db)
    await _current(db,stage,now=stamp())
    if before!=await binding(db,stage,allow_fenced=True) or stage.state!='held': raise Held('listening_recording_changed')
    # What was first heard stays saved as it was; the settled copy is its own file.
    settled=dump(transcript).encode();checksum=hashlib.sha256(settled).hexdigest()
    identity,key=str(uuid.uuid4()),str(uuid.uuid4())
    await asyncio.to_thread(configured_store().put_verified,key,settled,checksum)
    db.add(RecapAsset(id=identity,stage_id=stage.id,generation=stage.generation,digest=checksum,
        size=len(settled),media_type='application/json',storage_key=key))
    original=dict(original_binding=before,original_result=json.loads(stage.result_json),
        original_evidence=json.loads(stage.evidence_json))
    result=json.loads(stage.result_json)
    result['asset_ids']=[identity];result['report']['transcript_asset_id']=identity
    stage.result_json=dump(result);await db.flush()
    db.add(RecapRecovery(episode_id=stage.episode_id,stage_id=stage.id,action=AUTOMATIC,actor_id='speech-matcher',
        reason='Every number, result and owner matched; only spelling or plain words differed',
        before_json=dump(dict(binding=await binding(db,stage),review=review,**original))))
    await db.flush()
    await validate_speech(db,stage,result)
    result['status']='ok';result['report']['issues']=[]
    stage.result_json=dump(result);stage.state='succeeded';stage.reason='';stage.lease_until=0
    log.info('recap speech settled stage=%s differences=%s low_confidence=%s',ident[:12],differences,review is not None)


async def settle_held_speech(maker):
    """A finished recording never waits for a person; what cannot be settled is logged.

    The recording is already paid for, so this never asks the narrator again.
    """
    from app.services.recap_video.speech_match import Unmatched
    async with maker() as db:
        held=(await db.scalars(select(RecapStage.id).where(RecapStage.kind=='speech_check',
            RecapStage.state=='held',or_(RecapStage.reason.in_(WAITING),and_(
                RecapStage.reason.startswith('speech_not_'),RecapStage.reason!=NOT_SETTLED))).order_by(RecapStage.created_at).limit(10))).all()
    for ident in held:
        try:
            async with maker.begin() as db: await _settle(db,ident)
        except Held as exc:
            # A lapsed free check or a pause passes; the next tick looks again.
            log.info('recap speech waits stage=%s reason=%s',ident[:12],exc.code)
        except (Unmatched,ValueError,KeyError,TypeError,IndexError) as exc:
            detail=str(exc) if isinstance(exc,Unmatched) else f'{type(exc).__name__} {exc}'
            log.warning('recap speech not settled stage=%s %s',ident[:12],detail[:900])
            async with maker.begin() as db:
                await lock_control(db)
                stage=await db.get(RecapStage,ident)
                if stage.state=='held': stage.reason=NOT_SETTLED
