"""Free observations, edition-first withdrawal and audited free recovery.

No observation, spelling review or recovery can authorize a new paid request.
"""
import hashlib
import json
import logging
from functools import lru_cache
from pathlib import Path

from sqlalchemy import func, or_, select

from app.services.generation.models import ContentArtifact, stamp
from app.services.generation.recap_models import (RecapAttention, RecapDependency, RecapEpisode,
    RecapRecovery, RecapStage)
from app.services.generation.store import Conflict, Held, audit, data, digest, dump, lock_control

log = logging.getLogger(__name__)
AUTOMATIC_RETRY = 'automatic_media_retry'
MAX_RETRIES = 2
RETRY_AFTER = 900  # Long enough for a running worker to be given the new code.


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
    from app.services.recap_video.workflow import _current
    await lock_control(db)
    await require_admin_actor(db, actor_id)
    row = await db.get(RecapStage, stage_id, populate_existing=True)
    if not row or row.episode_id != episode_id or row.generation != expected_generation:
        raise Conflict('Checkpoint changed. Reload current episode evidence.')
    if row.kind not in ('speech_check', 'render', 'media_check') or row.state not in ('held', 'needs_attention'):
        raise Held('free_recovery_requires_held_free_checkpoint')
    await _current(db, row, now=stamp())
    return await _restart(db, row, action='resume_free', actor_id=actor_id, reason=reason)


async def _restart(db, row, *, action, actor_id, reason):
    """Queue one stopped free step again, with the steps that follow it. Never the narrator."""
    from app.services.recap_video.speech_reviews import bind_reviews
    episode_id = row.episode_id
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
        db.add(RecapRecovery(episode_id=episode_id, stage_id=stage.id, action=action,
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


@lru_cache(maxsize=1)
def worker_code():
    """Names the code the media worker runs; a change makes a stopped step worth another try."""
    from media import timeline
    package = Path(timeline.__file__).parent
    files = [*package.glob('*.py'), *package.glob('render/*.*'), package / 'controller' / 'bootstrap.py',
        *(Path(__file__).with_name(name) for name in ('audio.py', 'elevenlabs.py'))]
    return digest([[f.name, hashlib.sha256(f.read_bytes()).hexdigest()] for f in sorted(files)])[:16]


async def retry_stopped_media(maker):
    """Rendering and its final check are free, so a stop is tried again without a person.

    Twice for each version of the worker's code: once more for a slow machine,
    and again after a fix. A step refused for another reason (paused, withdrawn,
    script changed) stays as it is until that passes.
    """
    from app.services.recap_video.workflow import _current
    async with maker() as db:
        stopped = (await db.scalars(select(RecapStage.id).where(RecapStage.kind.in_(('render', 'media_check')),
            RecapStage.state.in_(('held', 'needs_attention')),
            or_(RecapStage.result_json != '', RecapStage.reason == 'free_retry_exhausted'))
            .order_by(RecapStage.created_at).limit(50))).all()
    for ident in stopped:
        try:
            async with maker.begin() as db:
                await lock_control(db)
                row = await db.get(RecapStage, ident)
                tried, last = (await db.execute(select(func.count(), func.max(RecapRecovery.created_at)).where(
                    RecapRecovery.stage_id == ident, RecapRecovery.action == AUTOMATIC_RETRY,
                    RecapRecovery.reason == 'Worker code ' + worker_code()))).one()
                if (row.state not in ('held', 'needs_attention') or tried >= MAX_RETRIES
                        or tried and stamp() < last + RETRY_AFTER):
                    continue
                await _current(db, row, now=stamp())
                await _restart(db, row, action=AUTOMATIC_RETRY, actor_id='self-repair',
                    reason='Worker code ' + worker_code())
                log.info('recap video step tried again kind=%s stage=%s try=%s', row.kind, ident[:12], tried + 1)
        except Held:
            continue  # Not current now; the next tick looks again.


# Public Task10 interfaces live here; larger qualification logic stays focused.
