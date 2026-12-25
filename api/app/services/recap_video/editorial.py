"""Explicit zero-provider editorial authority; paid receipts remain immutable."""
import json
from types import SimpleNamespace

from sqlalchemy import select

from app.config import get_settings
from app.services.generation.models import (ArtifactHead, GenerationAudit,
    GenerationOperation, ProviderAttempt)
from app.services.generation.store import Held, digest, dump, lock_control
from app.services.recap_video.qualification import require_admin_actor

TTL = 900


async def _receipts(db, job):
    rows = list((await db.scalars(select(ProviderAttempt).where(
        ProviderAttempt.operation_id == job.id).order_by(ProviderAttempt.stage, ProviderAttempt.id))).all())
    if len(rows) != job.calls or not rows or any(r.state != 'received' or r.usage_state != 'known'
            or r.cost_microusd is None or not r.receipt_json for r in rows):
        raise Held('recap_editorial_receipts_unsettled')
    values = [dict(id=r.id, stage=r.stage, generation=r.generation, request_digest=r.request_digest,
        request_json=r.request_json, receipt_json=r.receipt_json, cost_microusd=r.cost_microusd,
        usage_state=r.usage_state, state=r.state, provider=r.provider, account_key=r.account_key,
        model=r.model, usage_json=r.usage_json, pricing_json=r.pricing_json, provider_request_id=r.provider_request_id,
        status_code=r.status_code, error_code=r.error_code, settled_at=r.settled_at) for r in rows]
    return rows, digest(values)


def _validate(script, review, saved, *, require_renderable=True):
    from sleeper_dynasty.llm.recap_video_writer import Script, Review
    from sleeper_dynasty.engine.recap_video_claims import validate_script
    from sleeper_dynasty.engine.recap_narration import narration_chunks
    try:
        normalized = Script.model_validate(script).model_dump(exclude_unset=True)
        # Do not silently normalize a reviewed payload into different content.
        if normalized != script or len(dump(review)) > 64000:
            raise ValueError()
        approval = Review.model_validate({k: review[k] for k in
            ('approved', 'issues', 'checked_segment_ids', 'checks')}).model_dump()
        if (review.get('reviewer_kind') not in ('delegated_ai_editorial_reviewer', 'human_editorial_reviewer')
                or not isinstance(review.get('reviewer_identity'), str) or not review['reviewer_identity'].strip()
                or len(review['reviewer_identity']) > 300
                or review.get('script_sha256') != digest(normalized)
                or review.get('article_digest') != saved['published_article']['digest']
                or not approval['approved'] or approval['issues'] or not all(approval['checks'].values())
                or set(approval['checked_segment_ids']) != {'opening', 'closing', *[s['id'] for s in script['segments']]}
                or len(approval['checked_segment_ids']) != len(script['segments']) + 2
                or validate_script(normalized, saved['claims'], saved['published_article'])):
            raise ValueError()
        narration_chunks(normalized)
        from media.timeline import scene_plan
        if require_renderable:
            scene_plan(normalized, saved['claims'])
        normalize = lambda value: ' '.join(value.casefold().split())
        prior = {normalize(p['premise']) for episode in saved.get('recent_premises', []) for p in episode['premises']}
        if any(normalize(p['premise']) in prior and not p.get('callback_reason', '').strip() for p in normalized['premises']):
            raise ValueError()
    except (ValueError, TypeError, KeyError):
        raise Held('recap_editorial_review_invalid') from None
    return normalized


async def require_editorial_artifact(db, artifact, *, require_renderable=True, require_preflight=True):
    """Exact durable alternate authority, never a broad managed-provenance bypass."""
    if not artifact or artifact.provenance != 'editorial_reviewed' or artifact.feature != 'recap_video':
        raise Held('recap_editorial_authority_invalid')
    payload = json.loads(artifact.payload_json)
    authority = await db.get(GenerationAudit, payload.get('editorial_authority_id', ''))
    if authority and authority.action == 'recap_editorial_retake_approved':
        from app.services.recap_video.editorial_retake import require_retake_artifact
        return await require_retake_artifact(db, artifact, require_renderable=require_renderable,
            require_preflight=require_preflight)
    job = await db.get(GenerationOperation, artifact.operation_id)
    if not authority or authority.action != 'recap_editorial_approved' or not job:
        raise Held('recap_editorial_authority_invalid')
    proof = json.loads(authority.after_json)
    preview = await db.get(GenerationAudit, proof.get('preview_id', ''))
    if not preview or preview.action != 'recap_editorial_preview':
        raise Held('recap_editorial_authority_invalid')
    manifest = json.loads(preview.after_json)
    saved = json.loads(job.payload_json)
    old = await db.get(GenerationOperation, proof.get('original_operation_id', ''))
    if not old:
        raise Held('recap_editorial_authority_invalid')
    _, receipt_digest = await _receipts(db, old)
    if (digest(manifest) != proof.get('preview_digest') or digest(payload) != artifact.digest
            or proof.get('artifact_id') != artifact.id or proof.get('artifact_digest') != artifact.digest
            or proof.get('operation_id') != job.id or job.artifact_id != artifact.id
            or job.kind != 'recap_editorial' or job.state != 'succeeded' or job.calls != 0 or job.max_calls != 0
            or job.active_key is not None or job.authorization_key != 'editorial:'+preview.id
            or job.actor_id != authority.actor_id or preview.actor_id != authority.actor_id
            or old.id != authority.target or old.id != preview.target or payload.get('original_operation_id') != old.id
            or digest(saved) != proof.get('source_digest') or digest(saved) != manifest['fence']['source_digest']
            or job.request_digest != digest(saved) or json.loads(artifact.facts_json) != saved
            or receipt_digest != manifest['fence']['receipt_digest']
            or old.state != manifest['fence']['original_state'] or old.generation != manifest['fence']['original_generation']
            or digest(json.loads(old.payload_json)) != manifest['fence']['original_source_digest']
            or {**json.loads(old.payload_json), 'media_qualification_digest': saved.get('media_qualification_digest')} != saved
            or old.request_digest != manifest['fence']['original_request_digest']
            or (job.subject, job.series_id, job.league_id) != (old.subject, old.series_id, old.league_id)
            or (artifact.subject, artifact.series_id, artifact.league_id) != (job.subject, job.series_id, job.league_id)
            or payload.get('script') != manifest['script'] or payload.get('claims') != saved['claims']
            or payload.get('episode_id') != saved['episode_id'] or payload.get('source_digest') != saved['source_digest']
            or payload.get('recap_facts_digest') != saved['recap_facts_digest']
            or payload.get('article_digest') != saved['published_article']['digest']):
        raise Held('recap_editorial_authority_changed')
    await require_admin_actor(db, job.actor_id)
    from app.services.generation.commands import require_actor
    await require_actor(db, SimpleNamespace(kind='generation', actor_id=job.actor_id, league_id=job.league_id,
        connection_generation=job.connection_generation))
    head = await db.get(ArtifactHead, artifact.subject)
    if not head or head.artifact_id != artifact.id or head.revision != artifact.revision or head.hold:
        raise Held('recap_editorial_head_changed')
    from app.services.recap_video.contracts import require_script_inputs
    from app.services.recap_video.workflow import require_script_preflight
    from app.services.generation.store import resolve_policy
    control = await lock_control(db)
    policy = await resolve_policy(db, job.series_id)
    if (get_settings().generation_emergency_pause or control.hold or job.epoch != manifest['fence']['epoch']
            or control.epoch != job.epoch or get_settings().generation_execution_epoch != job.epoch
            or digest(policy) != manifest['fence']['policy_digest']):
        raise Held('recap_editorial_execution_changed')
    await require_script_inputs(db, job.series_id, job.league_id, saved)
    if require_preflight:
        try:
            await require_script_preflight(db, saved)
        except Held as exc:
            if exc.code != 'media_qualification_changed':
                raise
            from app.services.recap_video.pronunciation import require_pronunciation_preflight
            await require_pronunciation_preflight(db,artifact)
    _validate(payload['script'], manifest['semantic_review'], saved, require_renderable=require_renderable)
    return job
