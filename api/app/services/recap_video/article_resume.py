"""Older approvals that let a corrected recap get its first video."""
import json

from sqlalchemy import select

from app.services.generation.models import GenerationAudit


async def first_video_resume_authorized(db, episode, article):
    """A resume binds one corrected article, never future revisions or retakes."""
    from app.services.recap_video.qualification import require_admin_actor
    rows = (await db.scalars(select(GenerationAudit).where(
        GenerationAudit.target == episode.episode_id,
        GenerationAudit.action == 'recap_video_corrected_article_resumed'))).all()
    for row in rows:
        proof = json.loads(row.after_json)
        if (proof.get('article_id') == article['artifact_id'] and proof.get('article_digest') == article['digest']
                and proof.get('facts_digest') == episode.facts_digest):
            await require_admin_actor(db, row.actor_id)
            return True
    return False
