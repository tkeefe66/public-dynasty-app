"""Content that is already there is never bought a second time."""
import asyncio
import json

import pytest
from sqlalchemy import func, select

from app.services.generation.models import (
    ArtifactHead,
    ContentArtifact,
    GenerationCandidate,
    GenerationOperation,
    GenerationPolicy,
    LeagueSeason,
    LeagueSeries,
    ProviderAttempt,
    stamp,
)
from app.services.generation.store import digest, dump

from tests.test_generation_admin import admin_db as review_db  # noqa: F401


def add_artifact(db, row, payload):
    artifact = ContentArtifact(id="saved-" + row.key, series_id=row.series_id, league_id=row.league_id,
        subject=row.subject, feature=row.feature, payload_json=dump(payload), digest=digest(payload),
        provenance="legacy_unreviewed", facts_json=dump({"facts": {"week": 4}}))
    db.add(artifact)
    db.add(ArtifactHead(subject=row.subject, artifact_id=artifact.id, revision=1))


def configure_automatic(db, *, gm_mode="automatic"):
    async def run():
        (await db.get(GenerationPolicy, "app")).value_json = dump({"paused": False, "features": {
            feature: {"mode": gm_mode if feature == "gm_rating_blurb" else "automatic"}
            for feature in ("trade_story", "gm_rating_blurb", "franchise_blurb", "analyst")}})
        (await db.get(LeagueSeason, "synthetic")).latest_week = 4
        series = await db.get(LeagueSeries, "series")
        series.activated_at, series.activation_week = stamp() - 1000, 1
    return run()


@pytest.mark.parametrize("feature", ["gm_rating_blurb", "franchise_blurb", "analyst"])
def test_automatic_admission_does_not_rebuy_manual_completion_but_next_week_can_run(review_db, feature):  # noqa: F811
    from app.services.generation.planner import observe
    from app.services.generation.worker import admit_automatic

    async def run():
        async with review_db.begin() as db:
            await configure_automatic(db)
            payload = {"facts": {"owner_name": "Owner"}, "season": 2026, "week": 4, "event_at": stamp()}
            row = await observe(db, series_id="series", league_id="synthetic", feature=feature,
                subject="manually-completed", event="2026:week:04", payload=payload)
            add_artifact(db, row, {"edition_type": "roast"} if feature == "analyst" else {
                "generation_period": {"season": 2026, "week": 4}, "blurb": "Already generated"})
            key = row.key
        await admit_automatic(review_db)
        async with review_db() as db:
            assert await db.scalar(select(func.count()).select_from(GenerationOperation)) == 1
            assert (await db.get(GenerationCandidate, key)).eligible_at == 0
        if feature.endswith("blurb"):
            async with review_db.begin() as db:
                (await db.get(LeagueSeason, "synthetic")).latest_week = 5
                await observe(db, series_id="series", league_id="synthetic", feature=feature,
                    subject="manually-completed", event="2026:week:05", payload={**payload, "week": 5})
            await admit_automatic(review_db)
            async with review_db() as db:
                jobs = (await db.scalars(select(GenerationOperation).where(
                    GenerationOperation.subject == "manually-completed"))).all()
                assert len(jobs) == 1 and jobs[0].state == "queued" and jobs[0].actor_kind == "scheduler"
                assert json.loads(jobs[0].payload_json)["week"] == 5
        async with review_db() as db:
            assert await db.scalar(select(func.count()).select_from(ProviderAttempt)) == 0
    asyncio.run(run())
