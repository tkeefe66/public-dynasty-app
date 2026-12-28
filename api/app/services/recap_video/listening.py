"""Settle exact saved speech evidence, by the app or by an administrator; never TTS."""
import asyncio
import json
import logging
import uuid
from sqlalchemy import select
from app.services.generation.models import stamp
from app.services.generation.recap_models import RecapAsset,RecapRecovery,RecapStage
from app.services.generation.store import Held,digest,dump,lock_control
from app.services.recap_video.qualification import require_admin_actor

log=logging.getLogger(__name__)
AUTOMATIC='automatic_speech_match'
MATCHER='speech-matcher'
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
    evidence=json.loads(stage.evidence_json)
    if evidence.get('listening_review_digest') and evidence['listening_review_digest']!=digest(proof['review']):
        raise Held('listening_review_changed')
    return proof['review']


async def review_kind(db,stage):
    """Never record the app's own match as a person having listened."""
    from app.services.recap_video.speech_match import VERIFIER
    return VERIFIER if await db.scalar(select(RecapRecovery.id).where(RecapRecovery.stage_id==stage.id,
        RecapRecovery.action==AUTOMATIC).limit(1)) else None


async def approve_listening(db,*,stage_id,expected_binding_digest,review,actor_id,reason,automatic=False):
    from app.services.recap_video.workflow import _current
    from app.services.recap_video.elevenlabs import validate_speech
    from app.services.recap_video.rendering import read
    from media.reviewed_speech import review_speech
    if not automatic: await require_admin_actor(db,actor_id)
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
    row=RecapRecovery(episode_id=stage.episode_id,stage_id=stage.id,action=AUTOMATIC if automatic else 'human_listening_approved',
        actor_id=actor_id,reason=reason,before_json=dump(dict(binding=await binding(db,stage),review=review,
            original_binding=current,original_result=original_result,original_evidence=original_evidence)))
    db.add(row);await db.flush()
    result=json.loads(stage.result_json)
    await validate_speech(db,stage,result)
    result['status']='ok';result['report']['issues']=[]
    stage.result_json=dump(result);stage.state='succeeded';stage.reason='';stage.lease_until=0
    return dict(review_id=row.id,stage_id=stage.id,state=stage.state,new_provider_calls=0)


async def settle_held_speech(maker):
    """A misheard name never waits for a person; anything else is logged and named.

    The recording is already paid for, so this never asks the narrator again.
    """
    from app.services.recap_video.rendering import read
    from app.services.recap_video.speech_match import Unmatched,automatic_review
    async with maker() as db:
        held=(await db.scalars(select(RecapStage.id).where(RecapStage.kind=='speech_check',
            RecapStage.state=='held',RecapStage.reason.in_(WAITING)).order_by(RecapStage.created_at).limit(10))).all()
    for ident in held:
        try:
            async with maker.begin() as db:
                stage=await db.get(RecapStage,ident)
                current=await binding(db,stage,allow_fenced=True)
                _,data=await read(db,current['transcript'][0])
                inputs=json.loads(stage.input_json)
                owners=[o['name'] for o in inputs['claims']['owners']]
                review=await asyncio.to_thread(automatic_review,inputs['script'],json.loads(data),
                    aliases=inputs['speech_review']['aliases'],names=owners)
                await approve_listening(db,stage_id=ident,expected_binding_digest=digest(current),review=review,
                    actor_id=MATCHER,reason='Only names or plain words were heard differently',automatic=True)
                log.info('recap speech settled stage=%s corrected=%s of=%s',ident[:12],
                    len(review['edits']),','.join(review['approved_issues']))
        except (Unmatched,KeyError,TypeError) as exc:
            detail=str(exc) if isinstance(exc,Unmatched) else type(exc).__name__
            log.warning('recap speech not settled stage=%s %s',ident[:12],detail[:300])
            async with maker.begin() as db:
                await lock_control(db)
                stage=await db.get(RecapStage,ident)
                if stage.state=='held' and stage.reason in WAITING: stage.reason='speech_not_matched'
        except Held as exc:
            # A lapsed free check or a pause passes; the next tick looks again.
            log.info('recap speech waits stage=%s reason=%s',ident[:12],exc.code)
