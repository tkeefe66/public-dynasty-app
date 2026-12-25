"""Free observations, edition-first withdrawal and audited free recovery.

No observation, spelling review or recovery can authorize a new paid request.
"""
import json

from sqlalchemy import select

from app.services.generation.models import ContentArtifact, stamp
from app.services.generation.recap_models import (RecapAttention, RecapDependency, RecapEpisode,
    RecapRecovery, RecapStage)
from app.services.generation.store import Conflict, Held, audit, data, digest, dump, lock_control


def qualified_episode_count(approvals: list[dict]) -> int:
    current = {row['episode_id']: row['passed'] for row in approvals}
    return sum(value is True for value in current.values())


async def attention(db, episode, state, reason):
    key = digest([episode, state, reason])
    if not await db.get(RecapAttention, key):
        db.add(RecapAttention(key=key, episode_id=episode, state=state, reason=reason))
        audit(db, 'api-observer', 'recap_attention', episode, reason)


async def bind_dependencies(db, episode):
    """Conservative context rule: all saved earlier periods in the same season.

    Immutable edges retain exactly which prior observation supported context.
    Narrowing is deferred until article/history claims expose typed operands.
    """
    priors = (await db.scalars(select(RecapEpisode).where(RecapEpisode.series_id == episode.series_id,
        RecapEpisode.season == episode.season, RecapEpisode.week < episode.week))).all()
    for prior in priors:
        if not prior.latest_observation_id or not prior.facts_digest:
            continue
        exists = await db.scalar(select(RecapDependency.id).where(RecapDependency.episode_id == episode.episode_id,
            RecapDependency.prior_episode_id == prior.episode_id,
            RecapDependency.observation_id == prior.latest_observation_id))
        if not exists:
            db.add(RecapDependency(episode_id=episode.episode_id, prior_episode_id=prior.episode_id,
                observation_id=prior.latest_observation_id, facts_digest=prior.facts_digest))


async def resume_free(db, episode_id, *, stage_id, expected_generation, actor_id, reason):
    from app.services.recap_video.qualification import require_admin_actor
    from app.services.recap_video.speech_reviews import bind_reviews
    from app.services.recap_video.workflow import _current
    await lock_control(db)
    await require_admin_actor(db, actor_id)
    row = await db.get(RecapStage, stage_id, populate_existing=True)
    if not row or row.episode_id != episode_id or row.generation != expected_generation:
        raise Conflict('Checkpoint changed. Reload current episode evidence.')
    if row.kind not in ('speech_check', 'render', 'media_check') or row.state not in ('held', 'needs_attention'):
        raise Held('free_recovery_requires_held_free_checkpoint')
    await _current(db, row, now=stamp())
    rows = list((await db.scalars(select(RecapStage).where(RecapStage.script_id == row.script_id,
        RecapStage.execution_revision == row.execution_revision))).all())
    paid = [stage for stage in rows if stage.kind == 'narrate']
    if not paid or any(stage.state != 'succeeded' for stage in paid):
        raise Held('completed_narration_required')
    affected = {row.id}
    while True:
        expanded = affected | {stage.id for stage in rows if stage.predecessor_id in affected}
        if expanded == affected:
            break
        affected = expanded
    binding = await bind_reviews(db, await db.get(ContentArtifact, row.script_id)) if row.kind == 'speech_check' else None
    for stage in rows:
        if stage.id not in affected:
            continue
        if stage.kind == 'narrate':
            raise Held('paid_recovery_not_permitted')
        db.add(RecapRecovery(episode_id=episode_id, stage_id=stage.id, action='resume_free',
            before_json=dump(data(stage)), actor_id=actor_id, reason=reason))
        inputs = json.loads(stage.input_json)
        if binding is not None:
            inputs['speech_review'] = binding
        stage.input_json, stage.input_digest = dump(inputs), digest(inputs)
        stage.generation += 1
        stage.state, stage.reason, stage.result_json = 'queued', '', ''
        stage.evidence_json, stage.lease_until, stage.failures, stage.next_attempt_at = '{}', 0, 0, 0
    audit(db, actor_id, 'recap_free_recovery', row.id, reason)
    return dict(stage_id=row.id, generation=row.generation, state=row.state)


# Public Task10 interfaces live here; larger qualification logic stays focused.
