"""Proof behind recap text the owner corrected by hand before 2026-12-25."""
import json

from sqlalchemy import select

from app.services.generation.models import ContentArtifact, ProviderAttempt
from app.services.generation.recap_models import RecapObservation
from app.services.generation.store import Held, digest
from app.services.recap_video.publication import serving_gate


async def receipt_binding(db, operation_id):
    rows = list((await db.scalars(select(ProviderAttempt).where(ProviderAttempt.operation_id == operation_id))).all())
    if not rows or any(r.state != 'received' or r.usage_state != 'known' or r.cost_microusd is None
                       or not r.receipt_json or r.error_code for r in rows):
        raise Held('editorial_revision_receipts_unsettled')
    return sorted([r.id, digest([r.receipt_json, r.cost_microusd])] for r in rows)


async def verify_review(db, episode, artifact):
    proof = json.loads(artifact.facts_json).get('operator_review', {})
    gate = await serving_gate(db)
    original = await db.get(ContentArtifact, proof.get('original_artifact_id', ''))
    observation = await db.get(RecapObservation, proof.get('observation_id', ''))
    if (not proof.get('reviewer') or not proof.get('review_notes') or not proof.get('actor_id')
            or proof.get('corrected_digest') != artifact.digest or proof.get('serving_epoch') != gate.epoch
            or not original or original.subject != artifact.subject or not original.operation_id
            or original.digest != proof.get('original_digest') or digest(json.loads(original.payload_json)) != original.digest
            or not observation or observation.episode_id != episode.episode_id
            or observation.snapshot_digest != proof.get('source_digest')
            or digest(json.loads(observation.snapshot_json)) != observation.snapshot_digest
            or await receipt_binding(db, original.operation_id) != proof.get('receipts')):
        raise Held('editorial_revision_review_changed')
    if proof.get('previous_artifact_id'):
        previous = await db.get(ContentArtifact, proof['previous_artifact_id'])
        if (not previous or previous.subject != artifact.subject
                or previous.digest != proof.get('previous_digest')
                or digest(json.loads(previous.payload_json)) != previous.digest):
            raise Held('editorial_revision_previous_changed')
    return proof
