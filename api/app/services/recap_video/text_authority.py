"""Member text authority is independent of media, with exact source evidence."""
import json

from sqlalchemy import select

from app.services.generation.models import ArtifactHead, ContentArtifact, GenerationAudit, GenerationOperation, GenerationOutbox, ProviderAttempt
from app.services.generation.store import Held, digest
from app.services.generation.recap_models import RecapObservation
from app.services.recap_video.readiness import evaluate_readiness


# Weeks whose recap was published before review records were kept, and which the
# owner accepted for a video as it stands: 2026 week 2, on 2026-12-29. Only for
# the leagues that get videos. A new entry is the owner's decision.
OWNER_ACCEPTED_WEEKS = {(2026, 2)}


async def _require_review(db, episode, job):
    """A record that this recap was checked when written, or the owner's own word for it."""
    if job and await db.scalar(select(ProviderAttempt.id).where(
            ProviderAttempt.operation_id == job.id, ProviderAttempt.stage > 0).limit(1)):
        return
    from app.services.recap_video.video_scope import is_video_series
    if (episode.season, episode.week) in OWNER_ACCEPTED_WEEKS and await is_video_series(db, episode.series_id):
        return
    raise Held('recap_text_original_review_required')


async def reviewed_article(db, episode):
    """Canonical head + delivered projection + original review receipts."""
    rows = (await db.scalars(select(ContentArtifact).join(ArtifactHead,
        ArtifactHead.artifact_id == ContentArtifact.id).where(
        ContentArtifact.feature == 'analyst', ContentArtifact.series_id == episode.series_id,
        ContentArtifact.league_id == episode.league_id, ArtifactHead.hold == ''))).all()
    matching = [r for r in rows if (json.loads(r.payload_json).get('season'),
        json.loads(r.payload_json).get('week')) == (episode.season, episode.week)]
    if len(matching) != 1:
        raise Held('recap_text_article_missing')
    artifact = matching[0]
    if episode.article_digest and episode.article_digest != artifact.digest:
        raise Held('recap_text_article_unprojected')
    payload = json.loads(artifact.payload_json)
    head = await db.get(ArtifactHead, artifact.subject)
    outbox = await db.scalar(select(GenerationOutbox).where(GenerationOutbox.key == 'artifact:' + artifact.id))
    if (digest(payload) != artifact.digest or payload.get('edition_type') != 'roast'
            or (payload.get('season'), payload.get('week')) != (episode.season, episode.week)
            or head.revision != artifact.revision or not outbox or not outbox.delivered or outbox.error
            or json.loads(outbox.payload_json).get('artifact_id') != artifact.id):
        raise Held('recap_text_article_changed')
    if artifact.provenance == 'operator_reviewed_correction':
        from app.services.recap_video.editorial_revision import verify_review
        proof = await verify_review(db, episode, artifact)
        original = await db.get(ContentArtifact, proof['original_artifact_id'])
        job = await db.get(GenerationOperation, original.operation_id)
        if not job or job.state != 'succeeded' or job.artifact_id != original.id or job.subject != artifact.subject:
            raise Held('editorial_revision_original_review_changed')
        return artifact, payload, job
    if artifact.provenance == 'reviewed_receipt_only_correction':
        proof = json.loads(artifact.facts_json).get('recovery_proof', {})
        from app.services.recap_video.publication import serving_gate
        gate = await serving_gate(db)
        original = await db.get(ContentArtifact, proof.get('article_id', ''))
        baseline = await db.get(RecapObservation, proof.get('baseline_observation_id', ''))
        if (proof.get('corrected_digest') != artifact.digest or not proof.get('editorial_review')
                or not proof.get('legacy_claim_proof') or proof.get('serving_epoch') != gate.epoch
                or not original or original.digest != proof.get('article_digest')
                or digest(json.loads(original.payload_json)) != original.digest
                or original.subject != artifact.subject or not original.operation_id
                or not baseline or baseline.episode_id != episode.episode_id
                or [baseline.id, baseline.snapshot_digest] not in proof.get('observation_digests', [])
                or digest(json.loads(baseline.snapshot_json)) != baseline.snapshot_digest):
            raise Held('recap_text_legacy_proof_changed')
        receipts = list((await db.scalars(select(ProviderAttempt).where(
            ProviderAttempt.operation_id == original.operation_id))).all())
        if (not receipts or any(r.cost_microusd is None for r in receipts)
                or sorted([r.id, digest([r.receipt_json, r.cost_microusd])] for r in receipts) != proof.get('receipt_digests')):
            raise Held('recap_text_legacy_receipts_changed')
        return artifact, payload, None
    job = await db.get(GenerationOperation, artifact.operation_id) if artifact.operation_id else None
    if not job or job.state != 'succeeded' or job.artifact_id != artifact.id or job.subject != artifact.subject:
        job = None
    await _require_review(db, episode, job)
    return artifact, payload, job


async def current_source(db, episode, *, last_valid=False):
    observation = await db.get(RecapObservation, episode.latest_observation_id)
    source = json.loads(observation.snapshot_json) if observation else {}
    if (not observation or observation.episode_id != episode.episode_id
            or digest(source) != observation.snapshot_digest or episode.source_digest != observation.snapshot_digest):
        raise Held('recap_text_source_integrity')
    if evaluate_readiness(source, None, episode.observed_at).code not in ('ready', 'facts_unstable', 'release_not_due'):
        if last_valid:
            observations = (await db.scalars(select(RecapObservation).where(
                RecapObservation.episode_id == episode.episode_id,
                RecapObservation.observed_at <= episode.observed_at).order_by(
                RecapObservation.observed_at.desc()))).all()
            for previous in observations:
                candidate = json.loads(previous.snapshot_json)
                if digest(candidate) != previous.snapshot_digest:
                    raise Held('recap_text_source_integrity')
                if evaluate_readiness(candidate, None, previous.observed_at).code in ('ready', 'facts_unstable', 'release_not_due'):
                    return candidate
        raise Held('recap_text_source_unavailable')
    return source


async def automatic_withdrawal(db, publication):
    if publication.hold:
        return False
    if not publication.withdrawn:
        return True
    query = select(GenerationAudit).where(
        GenerationAudit.target == publication.episode_id,
        GenerationAudit.action == 'recap_publication_withdrawn').order_by(
        GenerationAudit.created_at.desc())
    rows = list((await db.scalars(query)).all())
    exact = [r for r in rows if json.loads(r.after_json).get('authority_revision') == publication.authority_revision]
    latest = exact if exact else [r for r in rows if r.created_at == rows[0].created_at] if rows else []
    return bool(latest and all((r.actor_id, r.reason) in (
        ('api-observer', 'recap_facts_changed'), ('api-observer', 'recap_dependency_changed'),
        ('api-observer', 'recap_dependency_inventory_changed'),
        ('api-projector', 'Article revision requires reviewed media reattachment')) for r in latest))
