"""Free observations, edition-first withdrawal and audited free recovery.

No observation, spelling review or recovery can authorize a new paid request.
"""
import json

from sqlalchemy import select

from app.services.generation.models import ArtifactHead, ContentArtifact, stamp
from app.services.generation.recap_models import (RecapAttention, RecapDependency, RecapEpisode,
    RecapObservation, RecapProviderAttempt, RecapRecovery, RecapStage)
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


async def invalidate_episode(db, episode, reason, *, actor_id='api-observer'):
    from app.services.recap_video.publication import edition_row, withdraw_edition
    public = await edition_row(db, episode.league_id, episode.season, episode.week)
    withdrawn = None
    if public and not public.withdrawn:
        withdrawn = public.episode_id
        await withdraw_edition(db, episode.league_id, episode.season, episode.week,
            expected_revision=public.authority_revision, actor_id=actor_id, reason=reason)
    episode.lifecycle, episode.hold = 'correction', reason
    for stage in (await db.scalars(select(RecapStage).where(RecapStage.episode_id == episode.episode_id))).all():
        if stage.state != 'succeeded':
            stage.generation += 1
            stage.state, stage.reason, stage.lease_until = 'held', reason, 0
    for attempt in (await db.scalars(select(RecapProviderAttempt).where(
            RecapProviderAttempt.episode_id == episode.episode_id, RecapProviderAttempt.state == 'dispatching'))).all():
        attempt.state = 'unknown'
    await attention(db, episode.episode_id, 'correction', reason)
    return withdrawn


INVENTORY = 'recap_dependency_inventory_changed'


async def restore_inventory_withdrawals(db) -> int:
    """Undo withdrawals made only because an earlier week was collected late.

    That reason never meant a recap was wrong, and nothing else clears it: the
    automatic correction refuses any episode whose hold starts with
    recap_dependency. A recap withdrawn for any other reason, by anyone else,
    or held on its publication row is left exactly as it is.
    """
    from app.services.generation.models import GenerationAudit
    from app.services.recap_video.publication import edition_row
    episodes = (await db.scalars(select(RecapEpisode).where(
        RecapEpisode.lifecycle == 'correction', RecapEpisode.hold == INVENTORY))).all()
    for episode in episodes:
        public = await edition_row(db, episode.league_id, episode.season, episode.week)
        if public and public.withdrawn and not public.hold:
            last = await db.scalar(select(GenerationAudit).where(GenerationAudit.target == public.episode_id,
                GenerationAudit.action == 'recap_publication_withdrawn')
                .order_by(GenerationAudit.created_at.desc(), GenerationAudit.id.desc()).limit(1))
            if (last and (last.actor_id, last.reason) == ('api-observer', INVENTORY)
                    and json.loads(last.after_json).get('authority_revision') == public.authority_revision):
                current = public.projected_revision == public.authority_revision - 1
                public.withdrawn = False
                public.authority_revision += 1
                if current:
                    public.projected_revision = public.authority_revision
                audit(db, 'self-repair', 'recap_publication_restored', public.episode_id,
                      'Withdrawn only because an earlier week was collected late',
                      after={'authority_revision': public.authority_revision})
        # The next observation recomputes the state from the week's own facts.
        episode.lifecycle, episode.hold = ('ready' if episode.admitted_at else 'held'), ''
        for row in (await db.scalars(select(RecapAttention).where(RecapAttention.episode_id == episode.episode_id,
                RecapAttention.reason == INVENTORY))).all():
            row.state = 'resolved'
    return len(episodes)


async def saved_article(db, episode):
    """The article this episode published, or None when it never had one."""
    rows = (await db.scalars(select(ContentArtifact).join(ArtifactHead,
        ArtifactHead.artifact_id == ContentArtifact.id).where(ContentArtifact.feature == 'analyst',
        ContentArtifact.series_id == episode.series_id, ContentArtifact.league_id == episode.league_id))).all()
    for row in rows:
        payload = json.loads(row.payload_json)
        if ((payload.get('season'), payload.get('week')) == (episode.season, episode.week)
                and payload.get('edition_type') == 'roast'):
            return payload
    return None


async def produced_media(db, episode) -> bool:
    """A free preflight is not media: it checks a voice and makes nothing."""
    return bool(await db.scalar(select(RecapStage.id).where(RecapStage.episode_id == episode.episode_id,
        RecapStage.kind != 'preflight').limit(1)))


async def needs_earlier_weeks(db, episode) -> bool:
    """Whether a change to an earlier week can make this episode wrong.

    A recap written from its own period's facts cannot be. One with no saved
    evidence of that, but with something already public or produced, might be.
    """
    from app.services.recap_video.publication import edition_row
    from app.services.recap_video.text_authority import period_local
    article = await saved_article(db, episode)
    if article is not None:
        return not period_local(article)
    return bool(episode.article_digest or await edition_row(db, episode.league_id, episode.season, episode.week)
                or await produced_media(db, episode))


async def remaining_correction(db, episode, snapshot, hold) -> str:
    """The correction hold this episode still needs, or '' when none is left.

    These holds used to be permanent, so a week kept the label after its recap
    was corrected, after the facts went back, and when it had no recap at all.
    Produced media keeps its own explicit recovery.
    """
    from app.services.recap_video.publication import edition_row
    from app.services.recap_video.text_authority import period_local, text_source_digest
    public = await edition_row(db, episode.league_id, episode.season, episode.week)
    if (public or await db.scalar(select(RecapProviderAttempt.id).where(
            RecapProviderAttempt.episode_id == episode.episode_id).limit(1))
            or await produced_media(db, episode)):
        return hold
    article = await saved_article(db, episode)
    if article is None:
        return hold if episode.article_digest else ''
    original = article.get('facts', {}).get('source_snapshot')
    if not period_local(article) or not original:
        return hold
    if text_source_digest(article, original) == text_source_digest(article, snapshot):
        return ''
    return 'recap_facts_changed'  # Its own week differs: correctable without any history.


async def withdraw_changed(db, episode, snapshot):
    from app.services.recap_video.readiness import competitive_digest, evaluate_readiness, previous_competitive_digest
    from app.services.recap_video.publication import edition_row
    if not episode.facts_digest or await previous_competitive_digest(db, episode) == competitive_digest(snapshot):
        return []
    # Missing/incomplete sources are an evidence hold, not a proved stat correction.
    if evaluate_readiness(snapshot,None,stamp()).code not in ('facts_unstable','release_not_due','ready'):
        return []
    result = []
    public=await edition_row(db,episode.league_id,episode.season,episode.week)
    has_media=await db.scalar(select(RecapStage.id).where(RecapStage.episode_id==episode.episode_id).limit(1))
    changed = await invalidate_episode(db, episode, 'recap_facts_changed') if public or episode.article_digest or has_media else None
    if changed:
        result.append(changed)
    dependent_ids = (await db.scalars(select(RecapDependency.episode_id).where(
        RecapDependency.prior_episode_id == episode.episode_id).distinct())).all()
    for ident in dependent_ids:
        later = await db.get(RecapEpisode, ident)
        if later and await needs_earlier_weeks(db, later):
            changed = await invalidate_episode(db, later, 'recap_dependency_changed')
            if changed:
                result.append(changed)
    return result


async def observe_correction(db, episode_id: str, snapshot: dict, now: int) -> dict:
    from app.services.recap_video.readiness import observe_period, EpisodeKey
    await lock_control(db)
    episode = await db.get(RecapEpisode, episode_id)
    if not episode:
        raise Held('recap_episode_missing')
    withdrawn = await withdraw_changed(db, episode, snapshot)
    await observe_period(db, EpisodeKey(episode.series_id, episode.season, episode.period_id), snapshot, now)
    return dict(episode_id=episode_id, withdrawn=withdrawn)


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
from app.services.recap_video.qualification import qualification_status, record_preview_approval
