"""Which ready content is already written, so it is never bought twice."""
from __future__ import annotations

import json
from collections import defaultdict

from sqlalchemy import select

from app.services.generation.models import ArtifactHead, ContentArtifact, GenerationOperation


def _period(payload):
    season, week = payload.get("season"), payload.get("week")
    if type(season) is int and season > 0 and type(week) is int and week >= 0:
        return {"season": season, "week": week}
    return None


def _completed(row, payload, operations, artifact):
    succeeded = [job for job in operations if job.state == "succeeded"]
    if any(job.request_digest == row.digest for job in succeeded):
        return True
    # A rewrite is a new request, not the event it revises.
    if payload.get("correction_base"):
        return False
    if artifact:
        saved = json.loads(artifact.payload_json)
        if row.feature == "trade_story":
            return True
        if row.feature == "analyst" and saved.get("edition_type", "roast") == "roast":
            return True
        if row.feature.endswith("blurb") and _period(payload):
            if saved.get("generation_period") == _period(payload):
                return True
    # Successful operations retain immutable facts even if the latest candidate
    # digest has moved. A completed week is not newly missing after a refresh.
    for job in succeeded:
        if job.feature != row.feature:
            continue
        saved = json.loads(job.payload_json)
        if row.feature == "trade_story" or (_period(payload) and _period(saved) == _period(payload)):
            return True
    return False


async def completed_candidate_keys(db, rows):
    if not rows:
        return set()
    subjects = {row.subject for row in rows}
    operations = defaultdict(list)
    for job in (await db.scalars(select(GenerationOperation).where(
            GenerationOperation.kind == "generation", GenerationOperation.subject.in_(subjects)))).all():
        operations[job.subject].append(job)
    heads = {head.subject: head for head in (await db.scalars(select(ArtifactHead).where(
        ArtifactHead.subject.in_(subjects)))).all()}
    artifacts = {artifact.id: artifact for artifact in (await db.scalars(select(ContentArtifact).where(
        ContentArtifact.id.in_([head.artifact_id for head in heads.values()])))).all()}
    return {row.key for row in rows if _completed(row, json.loads(row.payload_json), operations[row.subject],
        artifacts.get(heads[row.subject].artifact_id) if row.subject in heads else None)}
