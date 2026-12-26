"""The owner's three controls: writing on or off, and "try again".

Nothing here approves, reviews or releases a piece of content. Writing runs by
itself inside the monthly limit; these only stop it, start it, or ask for one
more round of tries on something that has used all of its own.
"""
import json
import re

from sqlalchemy import func, select

from app.config import get_settings
from app.services.generation.commands import FREE_REFRESH_KINDS, OWNER_RETRY, cancel, reoffer
from app.services.generation.models import (
    ContentArtifact, GenerationAudit, GenerationOperation, GenerationOutbox, GenerationPolicy)
from app.services.generation.store import Conflict, Held, audit, data, lock_control, resolve_policy, save_policy

PUBLISH_RETRIES = 5


async def set_writing(db, on: bool, actor: str) -> dict:
    """One switch. Everything saved stays readable either way."""
    control = await lock_control(db)
    before = data(control)
    if not on:
        if not control.hold.startswith("restore_"):
            control.hold = "owner_paused"
    else:
        epoch = get_settings().generation_execution_epoch
        if not epoch:
            raise Held("execution_epoch_missing")
        if control.hold.startswith("restore_"):
            # A restored database must be reconciled first: it may have
            # forgotten work that was already paid for.
            if control.epoch == epoch:
                raise Held("fresh_execution_epoch_required")
            from app.services.generation.recovery import financial_digest, require_restore_report
            report = await require_restore_report(db)
            if json.loads(report.report_json)["financial_digest"] != await financial_digest(db):
                raise Held("restore_financial_evidence_changed")
        control.epoch, control.hold = epoch, ""
        row = await db.get(GenerationPolicy, "app")
        saved = json.loads(row.value_json) if row else {}
        if saved.get("paused") is not False:
            await save_policy(db, "app", {**saved, "paused": False}, row.revision if row else 0,
                              actor, "Writing switched on")
    control.revision += 1
    audit(db, actor, "writing_on" if on else "writing_off", "global",
          "The owner switched writing " + ("on" if on else "off"), before, data(control))
    return await resolve_policy(db)


async def publication_retries(db, outbox_id: str) -> int:
    return await db.scalar(select(func.count()).select_from(GenerationAudit).where(
        GenerationAudit.action == "projection_retry", GenerationAudit.target == outbox_id))


async def retry_publication(db, row: GenerationOutbox, actor: str) -> None:
    """Put saved writing in front of readers again. Makes no AI request."""
    before = {"error": row.error}
    row.error = ""
    audit(db, actor, "projection_retry", row.id, "Publish the saved writing again; no AI request", before, {})


async def try_again(db, ident: str, actor: str) -> dict:
    """Start again something only the owner can release, such as work in a restored database."""
    await lock_control(db)
    outbox = await db.get(GenerationOutbox, ident)
    if outbox:
        if outbox.delivered or not outbox.error:
            raise Conflict("This was already published.")
        await retry_publication(db, outbox, actor)
        return {"id": ident, "state": "publishing"}
    job = await db.get(GenerationOperation, ident)
    if not job or job.state not in ("held", "needs_attention"):
        raise Conflict("This has already moved on. Reload to see where it is now.")
    await cancel(db, job.id, actor, "The owner asked for another try")
    if job.kind in FREE_REFRESH_KINDS:
        return {"id": ident, "state": "queued"}  # the next scheduled import starts fresh
    job.reason = OWNER_RETRY
    await reoffer(db, job)
    return {"id": ident, "state": "queued"}


async def failed_publications(db) -> list[tuple[GenerationOutbox, ContentArtifact]]:
    """Finished writing that did not reach readers, with its saved content."""
    rows = (await db.execute(select(GenerationOutbox, ContentArtifact).join(
        ContentArtifact, GenerationOutbox.key == "artifact:" + ContentArtifact.id).where(
            GenerationOutbox.kind == "artifact", GenerationOutbox.delivered.is_(False),
            GenerationOutbox.error != "", ContentArtifact.feature != "recap_video")
        .order_by(GenerationOutbox.created_at).limit(100))).all()
    return [(outbox, artifact) for outbox, artifact in rows]


def label(row) -> str:
    """What a stopped piece of writing is about, in the owner's words."""
    payload = json.loads(row.payload_json or "{}")
    facts = payload.get("facts") or {}
    owners = [side["owner_name"] for side in facts.get("sides") or [] if side.get("owner_name")]
    if owners:
        return " and ".join(dict.fromkeys(owners))
    if payload.get("week") and row.feature in ("analyst", "recap_video"):
        return f"Week {payload['week']}, {payload.get('season')}"
    return str(facts.get("owner_name") or "")


CAUSES = (
    (r"restore_|quarantine", "The database was restored and has not been checked yet."),
    (r"provider_key_missing", "The writing service key is missing."),
    (r"archive_|projection_failed|publication", "The finished text could not be saved to the league page."),
    (r"membership_removed|actor_removed|admin_permission", "Nobody with access to this league could run it."),
    (r"provider_outcome_unknown|receipt|response_invalid", "The writing service did not return a usable answer."),
)


def cause(reason: str) -> str:
    for pattern, text in CAUSES:
        if re.search(pattern, reason):
            return text
    return "The text has not passed its fact check yet."

