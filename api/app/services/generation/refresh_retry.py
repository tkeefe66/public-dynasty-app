"""Bounded automatic recovery for failed free data refreshes.

One exception used to park a league's refresh until an administrator clicked
retry, while every scheduler run joined the parked job. Free collection buys
nothing, so it retries on its own a few times, then parks, and the scheduler
re-opens a parked job after a cooldown. Paid work never reaches this module.
"""
import logging

from sqlalchemy import select

from app.services.generation.commands import FREE_REFRESH_KINDS, require_actor
from app.services.generation.models import ProviderAttempt, stamp
from app.services.generation.store import Held, audit, dump

log = logging.getLogger(__name__)

MAX_AUTOMATIC_RETRIES = 4  # 15m, 30m, 1h, 2h; then parked for review
RECLAIM_AFTER_SECONDS = 6 * 3600
RECONNECT_REASON = "yahoo_reconnect_required"
RECLAIMABLE_REASONS = ("execution_failed", "results_not_ready", RECONNECT_REASON)


def reconnect_required(exc, league_id: str) -> bool:
    """A Yahoo credential refusal: retrying cannot help until a member reconnects."""
    if ".l." not in league_id:
        return False
    from fastapi import HTTPException

    from app.services.platform_client import YahooCredentialsMissing
    return isinstance(exc, YahooCredentialsMissing) or (
        isinstance(exc, HTTPException) and exc.status_code in (403, 409))


async def _free_of_provider_activity(db, job) -> bool:
    if job.kind not in FREE_REFRESH_KINDS or job.calls or job.max_calls:
        return False
    return not await db.scalar(select(ProviderAttempt.id).where(
        ProviderAttempt.operation_id == job.id).limit(1))


async def defer_failure(db, job) -> bool:
    """Requeue a failed free refresh with backoff. False once the allowance is spent."""
    if not await _free_of_provider_activity(db, job):
        return False
    if job.retry_count >= MAX_AUTOMATIC_RETRIES:
        return False
    now = stamp()
    job.retry_count += 1
    delay = 900 * 2 ** (job.retry_count - 1)
    job.next_attempt_at = now + delay
    job.state, job.reason = "queued", "execution_failed"
    job.worker_id, job.lease_until, job.updated_at = "", 0, now
    job.progress_json = dump({"stage": "retrying", "retry_at": job.next_attempt_at,
        "message": "The refresh hit an error and will retry automatically. Saved data stays available."})
    audit(db, job.actor_id, "refresh_retry_scheduled", job.id, "execution_failed",
          after={"next_attempt_at": job.next_attempt_at, "retry_count": job.retry_count})
    log.warning("Data refresh retry scheduled operation=%s retry=%s next_attempt_at=%s",
                job.id, job.retry_count, job.next_attempt_at)
    return True


async def reclaim_parked(db, job, *, now=None) -> str:
    """Scheduler-side recovery of a parked free refresh.

    Returns "requeued" when the same job may run again under its original
    actor, "superseded" when that actor's authorization is gone (the caller
    then submits fresh work under a currently valid member), or "" to leave it.
    """
    now = stamp() if now is None else now
    if (job.kind not in FREE_REFRESH_KINDS or job.state != "needs_attention"
            or job.reason not in RECLAIMABLE_REASONS
            or not await _free_of_provider_activity(db, job)):
        return ""
    try:
        await require_actor(db, job)
    except Held:
        # Reconnecting Yahoo issues a new connection generation, which the old
        # job can never satisfy. Retire it so it stops blocking the league.
        before = {"state": job.state, "reason": job.reason}
        job.state, job.reason, job.active_key = "superseded", "actor_authorization_changed", None
        job.generation += 1
        job.updated_at = now
        audit(db, "scheduler", "refresh_superseded", job.id, "actor_authorization_changed", before)
        return "superseded"
    if job.updated_at > now - RECLAIM_AFTER_SECONDS:
        return ""
    before = {"state": job.state, "reason": job.reason}
    job.state, job.reason, job.next_attempt_at, job.updated_at = "queued", "", 0, now
    job.progress_json = dump({"stage": "queued", "message": "Refresh queued for another automatic attempt."})
    audit(db, "scheduler", "refresh_reclaimed", job.id, "automatic retry after cooldown", before)
    return "requeued"
