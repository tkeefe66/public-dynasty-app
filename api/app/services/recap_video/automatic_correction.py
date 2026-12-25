"""Write a published recap again, once, when a game's winner changed.

Every other score correction leaves the published recap as it is (owner
decision 2026-12-25). The published text stays readable until the new one
replaces it, and the rewrite is ordinary automatic writing: the monthly limit
and the usual number of tries bound it.
"""
import json
import logging

from sqlalchemy import select

from app.services.generation.models import ArtifactHead, ContentArtifact, GenerationCandidate, stamp
from app.services.generation.store import Held, audit, digest, dump
from app.services.recap_video.text_authority import current_source

log = logging.getLogger(__name__)
KEY = 'automatic_recap_correction'


async def published_article(db, episode):
    """The recap members read for this period, with its saved text, or None."""
    rows = (await db.scalars(select(ContentArtifact).join(ArtifactHead,
        ArtifactHead.artifact_id == ContentArtifact.id).where(ContentArtifact.feature == 'analyst',
        ContentArtifact.series_id == episode.series_id, ContentArtifact.league_id == episode.league_id))).all()
    for row in rows:
        payload = json.loads(row.payload_json)
        if ((payload.get('season'), payload.get('week')) == (episode.season, episode.week)
                and payload.get('edition_type') == 'roast'):
            return row, payload
    return None


async def collect_rewrite(db, episode):
    """Prepare the one rewrite. Free: nothing is bought here."""
    from app.services.recap_video.collector import edition_from_snapshot
    from app.services.recap_video.readiness import result_digest, source_ready
    if not episode.admitted_at:
        return None
    try:
        source = await current_source(db, episode)
    except Held:
        return None
    found = await published_article(db, episode)
    if not found or not source_ready(episode, source):
        return None
    artifact, old = found
    original = old.get('facts', {}).get('source_snapshot')
    if not original or result_digest(original) == result_digest(source):
        return None
    event = 'winner-changed'
    key = digest([artifact.subject, event])
    if await db.get(GenerationCandidate, key):
        return None  # Once per recap, whatever the scores do later.
    edition = edition_from_snapshot(source, generated_at=episode.observed_at, facts_digest=episode.facts_digest)
    payload = {'edition': edition, 'facts': edition['facts'], 'season': episode.season,
        'week': episode.week, 'period_id': episode.period_id, 'recap_facts_digest': episode.facts_digest,
        'source_snapshot': edition['facts']['source_snapshot'], 'event_at': episode.observed_at,
        'correction_base': artifact.id,
        'correction_reason': 'A score correction changed who won. This recap was written again.',
        KEY: {'episode_id': episode.episode_id, 'base_digest': artifact.digest}}
    row = GenerationCandidate(key=key, series_id=episode.series_id, league_id=episode.league_id,
        feature='analyst', subject=artifact.subject, event=event, payload_json=dump(payload),
        digest=digest(payload), eligible_at=stamp(), hold='')
    db.add(row)
    audit(db, 'api-observer', 'recap_rewrite_prepared', episode.episode_id,
          'A corrected score changed the winner of a published game', after={'candidate': key})
    log.info('Recap will be written again: a winner changed league=%s week=%s', episode.league_id, episode.week)
    await db.flush()
    return row
