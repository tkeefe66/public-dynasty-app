"""Explicit narration-only amendments; canonical editorial text never changes."""
import json

from sqlalchemy import select

from app.services.generation.models import ContentArtifact, GenerationAudit
from app.services.generation.recap_models import RecapStage, RecapRecovery
from app.services.generation.store import Held, digest
from app.services.recap_video.qualification import require_admin_actor, evidence_hashes


async def _continuity(db,artifact):
    """Only current requalification of the same account/voice/settings/rate."""
    from app.services.recap_video.elevenlabs import qualification
    from app.services.recap_video.workflow import require_media_preflight
    payload=json.loads(artifact.payload_json)
    authority=await db.get(GenerationAudit,payload['editorial_authority_id'])
    proof=json.loads(authority.after_json)
    preview=await db.get(GenerationAudit,proof['preview_id'])
    old=json.loads(preview.after_json)['budget']['rate_snapshot']['qualification']
    current=await qualification(db,payload['episode_id'])
    if any(old[key]!=current[key] for key in ('config','metadata','rate_snapshot')):
        raise Held('pronunciation_base_voice_changed')
    evidence=await require_media_preflight(db,payload['episode_id'])
    return dict(qualification=current,preflight=evidence)


async def require_pronunciation_stage(db,stage):
    authority=await db.scalar(select(RecapRecovery).where(RecapRecovery.stage_id==stage.id,RecapRecovery.action=='pronunciation_amendment_authority'))
    locators=json.loads(stage.input_json).get('paid',{}).get('request',{}).get('pronunciation_dictionary_locators')
    if not authority:
        if locators: raise Held('pronunciation_authority_required')
        return None
    value=json.loads(authority.before_json)
    approval=await db.get(GenerationAudit,value['approval_id'])
    if not approval or approval.action!='recap_pronunciation_approved' or approval.target!=stage.episode_id:
        raise Held('pronunciation_authority_changed')
    approved=json.loads(approval.after_json);preview=await db.get(GenerationAudit,approved['preview_id'])
    evidence_hashes(approved.get('sample_evidence'),('dictionary_readback','sample_request','sample_audio','human_listening_review'))
    manifest=json.loads(preview.after_json)
    await require_admin_actor(db,approval.actor_id)
    artifact=await db.get(ContentArtifact,stage.script_id)
    source=await db.get(RecapStage,value['source_stage_id'])
    expected=json.loads(source.input_json)
    if stage.kind=='narrate':
        request=next((r for r in manifest['requests'] if r['stage_id']==source.id),None)
        if not request: raise Held('pronunciation_authority_changed')
        expected['paid']={k:request[k] for k in ('request','rate_snapshot','max_microusd')}
    if (preview.action!='recap_pronunciation_preview' or preview.actor_id!=approval.actor_id
            or digest(manifest)!=approved['preview_digest'] or manifest['script_id']!=stage.script_id
            or approved['sample_evidence']['dictionary_readback']!=manifest['dictionary']['content_digest']
            or manifest['script_digest']!=artifact.digest or manifest['execution_revision']!=stage.execution_revision
            or value['input_digest']!=stage.input_digest or digest(expected)!=stage.input_digest):
        raise Held('pronunciation_authority_changed')
    current=await _continuity(db,artifact)
    if current!=manifest['continuity']:
        renewals=(await db.scalars(select(RecapRecovery).where(RecapRecovery.stage_id==stage.id,
            RecapRecovery.action=='pronunciation_free_requalified').order_by(RecapRecovery.created_at.desc(),RecapRecovery.id.desc()))).all()
        if not renewals: raise Held('pronunciation_authority_changed')
        renewal=renewals[0];await require_admin_actor(db,renewal.actor_id)
        renewed=json.loads(renewal.before_json)
        if (renewed['approval_id']!=approval.id or renewed['input_digest']!=stage.input_digest
                or renewed['continuity']!=current or renewed['script_digest']!=artifact.digest):
            raise Held('pronunciation_authority_changed')
    return current['preflight']


async def require_pronunciation_preflight(db,artifact):
    from app.services.recap_video.admin_actions import active_stages
    rows=await active_stages(db,json.loads(artifact.payload_json)['episode_id'])
    if not rows or any(row.script_id!=artifact.id for row in rows):
        raise Held('media_qualification_changed')
    for stage in rows:
        if await require_pronunciation_stage(db,stage) is None:
            raise Held('media_qualification_changed')
