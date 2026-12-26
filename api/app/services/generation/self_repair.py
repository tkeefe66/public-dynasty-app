"""Stopped work repairs itself. Nothing here waits for an approval.

The worker sweeps every stopped job every five minutes:

- A free data import keeps trying. One whose member lost their Yahoo sign-in is
  closed, so the next import can start under a member who is connected.
- Writing interrupted by something passing (a restart, a pause, a file that was
  busy) continues from where it stopped. Answers already paid for are reused.
- Writing that failed is closed and written again: three times quickly, then
  once a day for a week, then once a week. It never stops for a person.
- Writing a full monthly limit stopped continues once there is room.
- Finished writing that did not reach the page is put there again, which makes
  no AI request.

The owner is asked for two things only: a Yahoo sign-in a member has to renew,
and work in a restored database, which may not know what was already paid for.
"""
import json
import logging

from sqlalchemy import func, select

from app.config import get_settings
from app.services.generation import controls, failure_ledger, owner_alert
from app.services.generation.commands import (
    FREE_REFRESH_KINDS, OWNER_RETRY, REWRITE, UNRESOLVED_OUTCOMES, cancel, reoffer)
from app.services.generation.free_retry import is_free, resume_parked, retry_delay
from app.services.generation.models import (
    ArtifactHead, ContentArtifact, GenerationAudit, GenerationCandidate, GenerationOperation,
    ProviderAttempt, stamp)
from app.services.generation.reconnect import job_link, leagues_needing_reconnect, link_state
from app.services.generation.store import Conflict, Held, audit, lock_control, resolve_policy

log = logging.getLogger(__name__)

ACTOR = "self-repair"
INTERVAL = 300
MAX_RESUMES = 4
MAX_WRITES = 3
MAX_CLOSED = 12  # attempts that never sent a request cost nothing, but must still slow down
DAILY_WRITES = 7  # one a day after the quick ones, then one a week
DELAYS = (300, 1800, 7200, 21600)
LIMIT_RECHECK = 6 * 3600
LIMIT_REASONS = ("monthly_limit_reached", "monthly_limit_reserved", "legacy_budget_reached", "legacy_budget_unknown",
                 "recap_historical_accounting_unknown")
# The job itself is sound; what stopped it passes. Everything else is closed
# and written again from the current facts.
PASSING = ("worker_shutdown", "writing_paused", "publication_failed", "archive_busy", "owner_paused",
           "provider_grant_changed", "feature_breaker_open", "feature_paused", "manual_only",
           "publication_paused", "resume_review_required", "source_error", "emergency_pause",
           "app_paused", "restore_quarantine", "concurrency_busy", "series_concurrency_busy",
           "provider_cooldown", "provider_key_missing", "worker_draining", "receipt_persistence_failed")

STATUS: dict = {}
_last_sweep = 0


def _due(job, now: int, step: int) -> bool:
    return now >= job.updated_at + DELAYS[min(step, len(DELAYS) - 1)]


def _period(row) -> tuple:
    payload = json.loads(row.payload_json or "{}")
    return payload.get("season"), payload.get("week")


async def _tries(db, job) -> tuple[int, int]:
    """(attempts that sent a request, all attempts) at this one piece of content.

    Counting restarts when the owner presses Try again. A weekly blurb and a
    recap rewritten after its winner changed are new content, with their own.
    """
    same = select(GenerationOperation).where(
        GenerationOperation.subject == job.subject, GenerationOperation.kind == "generation")
    since = await db.scalar(select(func.max(GenerationOperation.updated_at)).where(
        GenerationOperation.subject == job.subject, GenerationOperation.reason == OWNER_RETRY)) or 0
    rows = [row for row in (await db.scalars(same)).all()
            if (row.id == job.id or row.created_at >= since and row.reason != OWNER_RETRY)
            and row.candidate_key == job.candidate_key and _period(row) == _period(job)]
    return sum(row.calls > 0 for row in rows), len(rows)


async def _resume(db, job, now: int, reason: str) -> str:
    before = {"state": job.state, "reason": job.reason, "calls": job.calls}
    job.state, job.reason = "queued", ""
    job.updated_at, job.next_attempt_at = now, 0
    audit(db, ACTOR, "job_resumed", job.id, reason, before, {"state": "queued", "calls": job.calls})
    return "repaired"


async def _write_again(db, job, reason: str) -> str:
    await cancel(db, job.id, ACTOR, reason)
    # The scheduler writes a piece of content once per event and counts closed
    # jobs too. This reason is what tells it this one is to be written again.
    job.reason = REWRITE
    await reoffer(db, job)
    return "cleared"


async def _replaced(db, job) -> bool:
    """Whether readers already have this, or newer content has taken its place."""
    if job.artifact_id:
        return True
    head = await db.get(ArtifactHead, job.subject)
    if head and head.artifact_id != job.expected_artifact:
        artifact = await db.get(ContentArtifact, head.artifact_id)
        if artifact and artifact.created_at >= job.created_at:
            return True
    return False


async def repair_job(db, job, control, now: int) -> str:
    """Return repaired, cleared, waiting, retrying, failed or reconnect for one stopped job."""
    free = job.kind in FREE_REFRESH_KINDS
    link = await job_link(db, job)
    if link == "lost":
        if not free or not await is_free(db, job):
            return "reconnect"  # Only that member signing in to Yahoo can fix this.
        await cancel(db, job.id, ACTOR, "The member's Yahoo sign-in was lost; the next import starts fresh")
        return "cleared"
    if link == "rebind":
        # The same member signed in to Yahoo again and Yahoo listed this league
        # for them. Nothing about the job, its owner or its allowance changes.
        _, current = await link_state(db, job.actor_id, job.league_id)
        audit(db, ACTOR, "job_connection_rebound", job.id,
              "The same member reconnected Yahoo; continuing under the new sign-in",
              before={"connection_generation": job.connection_generation},
              after={"connection_generation": current})
        job.connection_generation = current
    if free:
        if await resume_parked(db, job):
            return "repaired"
        if now < job.updated_at + retry_delay(job.retry_count + 1):
            return "waiting"
        # Closed, not resumed: a stopped import blocks every later one, and a
        # fresh one reads the same public data under the current rules.
        await cancel(db, job.id, ACTOR, "This import stopped; the next scheduled one starts fresh")
        return "cleared"
    if job.feature == "recap_video" and not get_settings().videos_enabled:
        return await _write_again(db, job, "Videos are switched off")
    if await _replaced(db, job):
        await cancel(db, job.id, ACTOR, "This content is already published; closing the leftover attempt")
        return "cleared"
    if get_settings().generation_emergency_pause or control.hold or (await resolve_policy(db, job.series_id))["blocked_by"]:
        return "waiting"
    if job.reason in LIMIT_REASONS or job.reason.startswith("recap_budget_"):
        if now < job.updated_at + LIMIT_RECHECK:
            return "waiting"
        # Sends nothing by itself: the limit is checked again before a request.
        return await _resume(db, job, now, "The monthly limit may have room again")
    if job.reason == "restore_reapproval_required":
        return "failed"  # A restored copy may not know what was already paid for.
    attempts = (await db.scalars(select(ProviderAttempt).where(
        ProviderAttempt.operation_id == job.id, ProviderAttempt.stage > 0))).all()
    whole = all(row.state not in UNRESOLVED_OUTCOMES and not row.error_code for row in attempts)
    passing = whole and (job.reason in PASSING or job.reason == "provider_outcome_unknown"
                         or job.reason == "execution_failed" and job.calls < job.max_calls)
    if passing and job.retry_count < MAX_RESUMES:
        known = await failure_ledger.for_job(db, job)
        soon = failure_ledger.reliable(known) and now >= job.updated_at + failure_ledger.RELIABLE_DELAY
        if not soon and not _due(job, now, job.retry_count):
            return "waiting"
        job.retry_count += 1
        await failure_ledger.repair_started(db, job)
        return await _resume(db, job, now, "Continuing from the saved progress")
    sent, total = await _tries(db, job)
    if sent >= MAX_WRITES or total >= MAX_CLOSED:
        latest = await db.get(GenerationCandidate, job.candidate_key) if job.candidate_key else None
        if latest and _period(latest) != _period(job):
            # Last week's blurb would otherwise block this week's.
            return await _write_again(db, job, "Newer content has replaced this")
        slow = sent < MAX_WRITES + DAILY_WRITES and total < MAX_CLOSED + DAILY_WRITES
        if now < job.updated_at + (86400 if slow else 7 * 86400):
            return "retrying"
        return await _write_again(db, job, f"Attempt {total} did not finish; writing it again")
    if not _due(job, now, total - 1):
        return "waiting"
    return await _write_again(db, job, f"Attempt {total} did not finish; writing it again")


async def repair_publication(db, outbox, artifact, now: int) -> str:
    """Finished writing whose copy to the league page failed. No AI request."""
    head = await db.get(ArtifactHead, artifact.subject)
    if not head or head.artifact_id != artifact.id:
        outbox.delivered = True  # A later version is what readers should see.
        audit(db, ACTOR, "projection_superseded", outbox.id, "A later version replaced this one")
        return "cleared"
    tries = await controls.publication_retries(db, outbox.id)
    last = await db.scalar(select(func.max(GenerationAudit.created_at)).where(
        GenerationAudit.action == "projection_retry", GenerationAudit.target == outbox.id)) or 0
    if tries >= controls.PUBLISH_RETRIES and now < last + 86400:
        return "retrying"  # Once a day, for a cause that clears later.
    if now < last + DELAYS[min(tries, len(DELAYS) - 1)]:
        return "waiting"
    await controls.retry_publication(db, outbox, ACTOR)
    return "repaired"


async def log_unpriced(db, job_id: str):
    """Say which part of a response the app could not price, never its content."""
    rows = (await db.scalars(select(ProviderAttempt).where(
        ProviderAttempt.operation_id == job_id, ProviderAttempt.cost_microusd.is_(None)))).all()
    for row in rows:
        try:
            usage = json.loads(row.usage_json or "{}")
            body = json.loads(json.loads(row.receipt_json or "{}").get("body") or "{}")
        except (ValueError, TypeError, AttributeError):
            usage, body = {}, {}
        simple = {k: v for k, v in usage.items() if isinstance(v, (str, int, float, bool)) or v is None}
        nested = {k: sorted(v) for k, v in usage.items() if isinstance(v, dict)}
        log.warning("unpriced request operation=%s attempt=%s asked_model=%s answered_model=%s "
                    "status=%s usage=%s nested=%s", job_id, row.id, row.model,
                    body.get("model") if isinstance(body, dict) else None, row.status_code, simple, nested)


async def failures(db) -> list[dict]:
    """What failed its quick tries. Only a row that is not ``automatic`` needs the owner."""
    rows = []
    asked = STATUS.get("failed", [])
    for ident in [*asked, *STATUS.get("slow", [])]:
        job = await db.get(GenerationOperation, ident)
        if job and job.state in ("held", "needs_attention"):
            rows.append({"id": job.id, "league_id": job.league_id, "feature": job.feature or job.kind,
                         "about": controls.label(job), "cause": controls.cause(job.reason),
                         "since": job.updated_at, "automatic": ident not in asked})
    for outbox, artifact in await controls.failed_publications(db):
        if await controls.publication_retries(db, outbox.id) >= controls.PUBLISH_RETRIES:
            rows.append({"id": outbox.id, "league_id": artifact.league_id, "feature": artifact.feature,
                         "about": controls.label(artifact), "cause": controls.cause("projection_failed"),
                         "since": outbox.created_at, "automatic": True})
    return rows


async def sweep(db, now: int | None = None) -> dict:
    now = stamp() if now is None else now
    control = await lock_control(db)
    from app.services.generation.registry import activate_verified
    for series_id in await activate_verified(db):
        log.info("self-repair switched on league series=%s", series_id)
    jobs = (await db.scalars(select(GenerationOperation).where(
        GenerationOperation.state.in_(("held", "needs_attention")))
        .order_by(GenerationOperation.created_at).limit(200))).all()
    counts = {"repaired": 0, "cleared": 0, "waiting": 0, "retrying": 0, "failed": 0, "reconnect": 0}
    needs: dict = {}
    failed: list = []
    slow: list = []

    async def assess(ident, action):
        try:
            async with db.begin_nested():
                return await action
        except (Held, Conflict) as exc:
            log.info("self-repair will look again at %s: %s", ident, exc)
            return "waiting"
        except Exception:
            log.exception("self-repair could not assess %s", ident)
            return "retrying"

    for job in jobs:
        ident, before = job.id, (job.state, job.reason)
        outcome = await assess(ident, repair_job(db, job, control, now))
        counts[outcome] += 1
        if outcome == "failed":
            failed.append(ident)
            needs["job:" + ident] = owner_alert.describe(job.feature or "")
            if ident not in STATUS.get("failed", []):
                log.info("self-repair gave up operation=%s kind=%s feature=%s league=%s was=%s/%s fingerprint=%s",
                         ident, job.kind, job.feature, job.league_id, *before, job.failure_fingerprint)
                await log_unpriced(db, ident)
        elif outcome == "retrying":
            slow.append(ident)
            if ident not in STATUS.get("slow", []):
                log.info("self-repair slowed down operation=%s kind=%s feature=%s league=%s was=%s/%s fingerprint=%s",
                         ident, job.kind, job.feature, job.league_id, *before, job.failure_fingerprint)
                await log_unpriced(db, ident)
        elif outcome in ("repaired", "cleared"):
            log.info("self-repair %s operation=%s kind=%s feature=%s was=%s/%s",
                     outcome, ident, job.kind, job.feature, *before)
    for outbox, artifact in await controls.failed_publications(db):
        counts[await assess(outbox.id, repair_publication(db, outbox, artifact, now))] += 1
    for league in await leagues_needing_reconnect(db):
        needs["reconnect:" + league["league_id"]] = f"{league['name']}: a member needs to reconnect Yahoo"
    result = {**counts, "checked_at": now, "failed": failed, "slow": slow, "problems": await failure_ledger.top(db)}
    STATUS.clear()
    STATUS.update(result)
    if counts["repaired"] or counts["cleared"]:
        log.info("self-repair sweep %s", counts)
    return {**counts, "checked_at": now, "needs_owner": needs}


async def maybe_sweep(maker) -> None:
    """Called every worker cycle; does the work once per INTERVAL."""
    global _last_sweep
    now = stamp()
    if now < _last_sweep + INTERVAL:
        return
    _last_sweep = now
    async with maker.begin() as db:
        result = await sweep(db, now)
    try:
        # After the sweep's transaction, so no lock is held while sending.
        await owner_alert.maybe_send(maker, result["needs_owner"], now)
    except Exception as exc:
        log.warning("owner alert failed type=%s; the next sweep tries again", type(exc).__name__)
