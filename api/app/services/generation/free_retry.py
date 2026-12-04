"""Free data collection heals itself; it never waits on a person.

A league refresh and the Weekly Analyst collection read public sources and buy
nothing. When one stops on an ordinary error (a source refusing the server, a
timeout, a malformed payload) the only thing a reviewer could ever do was press
retry, and until they did the scheduler joined the stopped job instead of
starting another, which froze every league behind one upstream outage. These
jobs now retry on their own with a capped backoff, and a job an older build
parked for review is resumed by the next scheduler pass.

Paid work is untouched. Anything carrying a call allowance, a recorded call or
a provider attempt keeps the explicit review path.
"""
import logging
from datetime import UTC, datetime

from sqlalchemy import select

from app.services.generation.models import ProviderAttempt, stamp
from app.services.generation.store import audit, dump

log = logging.getLogger(__name__)

FREE_KINDS = ("refresh", "analyst_refresh")
FIRST_DELAY = 900
MAX_DELAY = 3 * 3600
RETRY_REASON = "retrying_after_failure"


def retry_delay(retry_count: int) -> int:
    """15 minutes, doubling, capped at three hours (the normal refresh cadence)."""
    return min(FIRST_DELAY * 2 ** min(max(retry_count, 1) - 1, 6), MAX_DELAY)


async def is_free(db, job) -> bool:
    if job.kind not in FREE_KINDS or job.calls or job.max_calls:
        return False
    return not await db.scalar(select(ProviderAttempt.id).where(
        ProviderAttempt.operation_id == job.id).limit(1))


async def defer_free_failure(db, job, code: str, error: BaseException | None = None) -> bool:
    """Queue a stopped free job for another attempt. False means leave it alone."""
    if not await is_free(db, job):
        return False
    now = stamp()
    job.retry_count += 1
    job.next_attempt_at = now + retry_delay(job.retry_count)
    job.state, job.reason = "queued", RETRY_REASON
    job.worker_id, job.lease_until, job.updated_at = "", 0, now
    retry_time = datetime.fromtimestamp(job.next_attempt_at, UTC).strftime("%H:%M UTC")
    detail = f"{type(error).__name__}: {error}"[:300] if error is not None else code
    job.progress_json = dump({"stage": "retrying", "retry_at": job.next_attempt_at,
        "attempts": job.retry_count, "last_error": detail,
        "message": f"The last attempt stopped. It retries automatically after {retry_time}."})
    from app.services.generation.failure_ledger import repair_started
    await repair_started(db, job)
    audit(db, job.actor_id or "scheduler", "refresh_retry_scheduled", job.id, code,
          after={"next_attempt_at": job.next_attempt_at, "retry_count": job.retry_count})
    log.warning("free refresh will retry operation=%s kind=%s league=%s attempt=%s next_attempt_at=%s",
                job.id, job.kind, job.league_id, job.retry_count, job.next_attempt_at)
    return True


async def resume_parked(db, job) -> bool:
    """Resume a free job an older build left waiting for review."""
    if job.state != "needs_attention" or job.reason != "execution_failed":
        return False
    if not await is_free(db, job):
        return False
    now = stamp()
    job.state, job.reason = "queued", RETRY_REASON
    job.next_attempt_at, job.worker_id, job.lease_until, job.updated_at = 0, "", 0, now
    job.progress_json = dump({"stage": "queued", "message": "Resumed automatically."})
    audit(db, "scheduler", "refresh_auto_resumed", job.id, "execution_failed")
    log.info("free refresh resumed automatically operation=%s kind=%s league=%s",
             job.id, job.kind, job.league_id)
    return True
