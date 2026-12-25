"""Explicit scoped operator commands. No provider network calls or generic retry."""
import json

from sqlalchemy import select

from app.services.generation.recap_models import RecapProviderAttempt, RecapRecovery, RecapStage
from app.services.generation.store import Held
from app.services.recap_video.qualification import require_admin_actor


async def active_stages(db, episode_id):
    rows = (await db.scalars(select(RecapStage).where(RecapStage.episode_id == episode_id,
        RecapStage.kind != 'preflight').order_by(RecapStage.revision.desc(), RecapStage.execution_revision.desc(), RecapStage.created_at, RecapStage.id))).all()
    if not rows:
        return []
    return [row for row in rows if (row.revision,row.execution_revision) == (rows[0].revision,rows[0].execution_revision)]


async def replacement_dispositions(db, stage):
    if stage.execution_revision == 1:
        return frozenset()
    proof = await db.scalar(select(RecapRecovery).where(RecapRecovery.stage_id == stage.id,
        RecapRecovery.action == 'bounded_replacement_authority'))
    if not proof:
        raise Held('replacement_authorization_required')
    await require_admin_actor(db,proof.actor_id)
    value=json.loads(proof.before_json)
    if (value['input_digest'] != stage.input_digest or value['script_id'] != stage.script_id
            or value['execution_revision'] != stage.execution_revision):
        raise Held('replacement_authorization_changed')
    approved=set()
    for ident in value['dispositioned']:
        attempt=await db.get(RecapProviderAttempt,ident)
        if not attempt or attempt.episode_id != stage.episode_id or attempt.state == 'dispatching':
            raise Held('replacement_disposition_changed')
        original = await db.get(RecapStage, attempt.stage_id)
        if (not original or original.script_id != stage.script_id
                or original.execution_revision >= stage.execution_revision):
            raise Held('replacement_disposition_changed')
        if attempt.state in ('abandoned','unknown') or (attempt.state == 'received' and attempt.error_code == 'response_invalid'):
            approved.add(ident)
    return frozenset(approved)


