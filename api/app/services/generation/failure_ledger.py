"""Remember why work fails and whether repairing it helped.

Logs said "execution_failed" for nearly every stop, so nobody (person or
program) could tell a one-off outage from a bug that fails every time. Each
distinct failure now has one row: what failed, how often, how many repairs were
tried and how many of those ended in finished work. Self-repair reads it back:
a failure that repairs never fix goes straight to the owner as a bug instead of
being retried, and one that repairs reliably fix is retried sooner.

It only ever changes when and whether a retry happens. It cannot raise a
request allowance or a spending limit.
"""
import logging
import re

from app.services.generation.commands import FREE_REFRESH_KINDS
from app.services.generation.models import GenerationFailure, stamp
from app.services.generation.store import digest

log = logging.getLogger(__name__)

# A failure is judged hopeless only after this many repairs, none of which worked.
HOPELESS_AFTER = 5
# One judged reliable (most repairs worked) is retried after this short wait.
RELIABLE_AFTER = 3
RELIABLE_DELAY = 60

_VOLATILE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|https?://\S+|\b[0-9a-f]{16,}\b|\d+", re.I)


def normalize(text: str) -> str:
    """Drop ids, links and numbers so the same bug reads the same every time."""
    return " ".join(_VOLATILE.sub("#", text).split())[:200]


def describe(job, code: str, error: BaseException | None = None) -> dict:
    from app.services.generation.store import Held
    plain = error is not None and not isinstance(error, Held)
    return {"kind": job.kind, "feature": job.feature, "code": code,
            "error_class": type(error).__name__ if plain else "",
            "sample": normalize(str(error)) if plain else ""}


async def record(db, job, code: str, error: BaseException | None = None) -> GenerationFailure:
    """Count one failure and remember it on the job. Never raises into the worker."""
    parts = describe(job, code, error)
    now = stamp()
    ident = digest(parts)
    row = await db.get(GenerationFailure, ident)
    if not row:
        row = GenerationFailure(fingerprint=ident, **parts, first_seen=now, count=0,
                                repairs_tried=0, repairs_worked=0)
        db.add(row)
    row.count += 1
    row.last_seen, row.last_operation_id = now, job.id
    job.failure_fingerprint = ident
    log.warning("failure recorded fingerprint=%s kind=%s feature=%s code=%s class=%s seen=%s "
                "repairs=%s/%s sample=%s", ident[:12], row.kind, row.feature, code, row.error_class,
                row.count, row.repairs_worked, row.repairs_tried, row.sample)
    return row


async def for_job(db, job) -> GenerationFailure:
    """The job's failure row, creating one from its stop reason for older jobs."""
    row = await db.get(GenerationFailure, job.failure_fingerprint) if job.failure_fingerprint else None
    if row:
        return row
    parts = describe(job, job.reason)
    ident = digest(parts)
    row = await db.get(GenerationFailure, ident)
    if not row:
        now = stamp()
        row = GenerationFailure(fingerprint=ident, **parts, first_seen=now, last_seen=now,
                                count=1, repairs_tried=0, repairs_worked=0, last_operation_id=job.id)
        db.add(row)
    job.failure_fingerprint = ident
    return row


def hopeless(row: GenerationFailure, job) -> bool:
    """Paid work only: free imports cost nothing to keep trying."""
    return (job.kind not in FREE_REFRESH_KINDS
            and row.repairs_tried >= HOPELESS_AFTER and row.repairs_worked == 0)


def reliable(row: GenerationFailure) -> bool:
    return row.repairs_tried >= RELIABLE_AFTER and row.repairs_worked * 5 >= row.repairs_tried * 4


async def repair_started(db, job) -> None:
    (await for_job(db, job)).repairs_tried += 1


async def work_finished(db, job) -> None:
    """A job that failed, was repaired and then finished proves the repair works."""
    if not job.failure_fingerprint:
        return
    row = await db.get(GenerationFailure, job.failure_fingerprint)
    if row and job.retry_count:
        row.repairs_worked = min(row.repairs_tried, row.repairs_worked + 1)
        log.info("repair worked fingerprint=%s kind=%s feature=%s code=%s repairs=%s/%s",
                 row.fingerprint[:12], row.kind, row.feature, row.code, row.repairs_worked, row.repairs_tried)
    job.failure_fingerprint = ""


async def top(db, limit: int = 5) -> list[dict]:
    """The most frequent failures that repairs have not reliably fixed."""
    from sqlalchemy import select
    rows = (await db.scalars(select(GenerationFailure).order_by(
        GenerationFailure.count.desc(), GenerationFailure.fingerprint).limit(50))).all()
    return [{"fingerprint": r.fingerprint[:12], "kind": r.kind, "feature": r.feature, "code": r.code,
             "error_class": r.error_class, "sample": r.sample, "count": r.count,
             "repairs_tried": r.repairs_tried, "repairs_worked": r.repairs_worked,
             "last_seen": r.last_seen} for r in rows if not reliable(r)][:limit]
