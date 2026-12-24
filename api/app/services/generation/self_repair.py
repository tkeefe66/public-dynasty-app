"""Stopped work repairs itself; a person is asked only when nothing is left to try.

Before this, every stopped or paused job waited for the owner, including the
ones whose only possible answer was "continue". The worker now sweeps them:

- A paused job continues by itself once nothing blocks it, through the same
  command the Continue button sends. It keeps its saved progress and its
  original request allowance, and the gateway rechecks every rule before any
  request, so this can never buy more than was already approved. Paid jobs get
  a few spaced attempts; free imports keep trying.
- Saved writing whose publication failed is published again (no AI request).
- A stopped attempt whose content is already published is closed.
- A safety stop tests itself: after a wait it lets one job through. A success
  clears the stop; a failure closes it again. After the last test it stays
  closed for the owner.

What still waits for the owner is what only they can decide: new paid
allowances (replacements), spending limits, unknown provider outcomes, a
restored database, and anything that has used up its attempts here.
"""
import json
import logging
from types import SimpleNamespace

from sqlalchemy import func, select

from app.services.generation import failure_ledger, owner_alert
from app.services.generation.commands import FREE_REFRESH_KINDS, REWRITE, cancel, require_actor
from app.services.generation.free_retry import is_free, resume_parked, retry_delay
from app.services.generation.models import GenerationOperation, stamp
from app.services.generation.reconnect import job_link, leagues_needing_reconnect, link_state
from app.services.generation.store import Conflict, Held, audit, dump, lock_control, resolve_policy

log = logging.getLogger(__name__)

ACTOR = "self-repair"
INTERVAL = 300
MAX_PAID_ATTEMPTS = 4
PAID_DELAYS = (300, 1800, 7200, 21600)
PROBE_DELAYS = (2 * 3600, 8 * 3600, 24 * 3600)
PAID_RESUMES_PER_FEATURE = 3
# These clear when the owner's own switch or a safety stop changes; the jobs
# behind them are waiting on that, not on a per-job decision.
GATES = ("writing_paused", "feature_breaker_open", "feature_paused", "manual_only")
OWNER_ACTIONS = ("replacement", "budget", "episode")

STATUS: dict = {}
_last_sweep = 0


def note_breaker_opened(item: dict, now: int) -> None:
    """Record when a safety stop closed, so its next test can be timed."""
    item["opened_at"] = now
    item.pop("probing", None)


def note_breaker_success(item: dict) -> None:
    """A finished job proves the feature works again; forget earlier tests."""
    for key in ("opened_at", "probes", "probing"):
        item.pop(key, None)


async def probe_breakers(db, control, now: int) -> list[str]:
    breakers = json.loads(control.breakers_json)
    threshold = (await resolve_policy(db))["policy"]["breaker_failures"]
    probed, changed = [], False
    for feature, item in breakers.items():
        if not item.get("open"):
            continue
        if "opened_at" not in item:
            item["opened_at"], changed = now, True
            continue
        probes = item.get("probes", 0)
        if probes >= len(PROBE_DELAYS) or now < item["opened_at"] + PROBE_DELAYS[probes]:
            continue
        # One more failure closes it again at once.
        item.update(open=False, failures=max(0, threshold - 1), probes=probes + 1, probing=True)
        probed.append(feature)
        changed = True
        audit(db, ACTOR, "breaker_probe", "global",
              f"Testing {feature} after its safety stop (test {probes + 1} of {len(PROBE_DELAYS)})",
              after={"feature": feature, "probes": probes + 1})
        log.warning("self-repair testing safety stop feature=%s test=%s", feature, probes + 1)
    if changed:
        control.breakers_json = dump(breakers)
        if probed:
            control.revision += 1
    return probed


def _due(job, now: int, known=None) -> bool:
    if job.kind in FREE_REFRESH_KINDS:
        return now >= job.updated_at + retry_delay(job.retry_count + 1)
    if known is not None and failure_ledger.reliable(known):
        return now >= job.updated_at + failure_ledger.RELIABLE_DELAY
    return now >= job.updated_at + PAID_DELAYS[min(job.retry_count, len(PAID_DELAYS) - 1)]


MAX_WRITES = 3
LIMIT_RECHECK = 86400
# Why a Weekly Analyst job stopped with nothing left to continue.
REWRITE_REASONS = ("execution_failed", "attempt_allowance_exhausted", "factual_review_rejected",
                   "saved_repair_valid_verdict_required")


async def fresh_attempt(db, job, control, now: int) -> str:
    """Close a failed story or blurb so the normal automatic rules write it again.

    A story or blurb that failed its content check had no way forward at all:
    no retry, no replacement, only the owner cancelling it by hand. Cancelling
    is the whole repair. The next league refresh sees the content is missing
    and the scheduler admits it under the same rules as any other automatic
    writing: the monthly limit, the safety stop, the league's settings. Nothing
    here starts a request or sets an allowance.

    Bounded three ways: at most MAX_WRITES attempts ever exist for one piece of
    content, less than half the monthly limit may be committed, and it never
    runs while the feature's safety stop is closed.
    """
    from app.repositories.app_settings import get_monthly_budget
    from app.services.generation.commands import UNRESOLVED
    from app.services.generation.models import ProviderAttempt
    from app.services.generation.planner import HISTORY_AUTO, history_auto

    reasons = REWRITE_REASONS if job.feature in ("analyst", "recap_video") else ("execution_failed",)
    from app.services.recap_video.video_scope import whole_season
    payload = json.loads(job.payload_json or "{}")
    video = job.feature == "recap_video" and await whole_season(db, job.series_id, payload)
    if (job.kind != "generation" or not (job.feature in HISTORY_AUTO or video) or not job.subject
            or job.state != "needs_attention" or job.reason not in reasons):
        return ""
    if json.loads(control.breakers_json).get(job.feature, {}).get("open"):
        return ""
    attempts = (await db.scalars(select(ProviderAttempt).where(
        ProviderAttempt.operation_id == job.id))).all()
    if len(attempts) != job.calls or any(
            row.state in UNRESOLVED or row.cost_microusd is None for row in attempts):
        return ""  # an unsettled charge: writing again could pay twice
    tries = select(func.count()).select_from(GenerationOperation).where(
        GenerationOperation.subject == job.subject, GenerationOperation.kind == "generation")
    if job.feature == "analyst" and job.candidate_key:
        # A recap rewritten because its week's scores were corrected is new
        # work with its own bound; it does not use up tries at this version.
        tries = tries.where(GenerationOperation.candidate_key == job.candidate_key)
    written = await db.scalar(tries)
    if written >= MAX_WRITES:
        return ""
    from app.services.generation.planner import history_allowed
    if not video and not await history_allowed(db, job.series_id, job.feature, payload, now):
        if await history_auto(db, job.feature, now):
            return ""  # the limit has room, so this is a season that ended: the owner's call
        return "waiting" if await get_monthly_budget(db) > 0 else ""
    await cancel(db, job.id, ACTOR, f"Self-repair: attempt {written} of {MAX_WRITES} failed its content "
                 "check; closing it so the automatic rules can write this again")
    # The scheduler buys a piece of content once per event and treats any
    # earlier job, cancelled ones included, as that purchase. This reason is
    # what tells it this one was closed in order to be written again.
    job.reason = REWRITE
    return "cleared"


async def after_limit(db, job, now: int) -> str:
    """A job a spending limit stopped: wait, then continue once there is room.

    Limits reset each month and the owner can raise them. Continuing sends
    nothing by itself: the same limit is checked again before any request, so
    a job that still does not fit stops again at no cost. Asked once a day.
    """
    if now - job.updated_at < LIMIT_RECHECK:
        return "waiting"
    from app.services.generation import administration
    try:
        await administration.job_action(db, job.id, SimpleNamespace(action="resume",
            expected_generation=job.generation, expected_state=job.state,
            reason="Self-repair: the spending limit may have room again"), ACTOR)
    except (Held, Conflict):
        job.updated_at = now
        return "waiting"
    return "repaired"


async def repair_job(db, job, control, now: int, budget: dict) -> str:
    """Return repaired, cleared, waiting, owner or reconnect for one stopped job."""
    from app.services.generation import administration
    from app.services.generation.bulk_jobs import blocked_reason
    from app.repositories.app_settings import get_monthly_budget
    from app.services.generation.planner import HISTORY_AUTO, history_auto
    from app.services.generation.resolution import resolution

    paid = job.kind not in FREE_REFRESH_KINDS
    if job.reason == "restore_reapproval_required":
        return "owner"
    link = await job_link(db, job)
    if link == "lost":
        if paid or not await is_free(db, job):
            # Only that member signing in to Yahoo again can fix this.
            return "reconnect"
        # A stopped free import blocks every later one for its league. Close it
        # so the next scheduled import starts under a member who is connected.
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
    if not paid and await resume_parked(db, job):
        return "repaired"
    guidance = await resolution(db, job)
    action = guidance["action"]
    if action == "budget":
        return await after_limit(db, job, now)
    if action == "replacement" and job.feature in ("analyst", "recap_video"):
        # The owner dropped approvals for the Weekly Analyst. A failed recap is
        # closed and written again under the automatic rules, three times at most.
        return await fresh_attempt(db, job, control, now) or "owner"
    if action in OWNER_ACTIONS:
        return "owner"
    if guidance.get("dead_end"):
        fresh = await fresh_attempt(db, job, control, now)
        if fresh:
            return fresh
    if action in ("wait", "related", "none", "settings"):
        return "waiting"
    if action == "saved":
        await cancel(db, job.id, ACTOR, "Content is already published; closing the leftover attempt")
        return "cleared"
    exhausted = paid and job.retry_count >= MAX_PAID_ATTEMPTS
    if action == "retry_publication":
        if exhausted:
            return "owner"
        if not _due(job, now):
            return "waiting"
        await administration.retry_projection(db, guidance["outbox_id"], SimpleNamespace(
            expected_error=guidance["expected_error"],
            reason="Self-repair: publish the saved writing again; no AI request"), ACTOR)
        job.retry_count += 1
        job.updated_at = now
        return "repaired"
    block = await blocked_reason(db, job, control)
    if block in GATES:
        return "waiting"
    # Old stories and blurbs that stopped for approval before that approval was
    # dropped. Their earlier attempts were spent against a rule that is gone,
    # so those attempts do not count against them.
    forgiven = False
    if paid and job.reason == "historical_approval_required" and job.feature in HISTORY_AUTO:
        if await history_auto(db, job.feature, now):
            forgiven = True
        elif await get_monthly_budget(db) > 0:
            return "waiting"  # over half the monthly limit; next month clears it
    if block or (exhausted and not forgiven):
        return "owner"
    known = await failure_ledger.for_job(db, job)
    # A job that stopped at a gate (a closed safety stop, a pause) did not fail:
    # every resume while the gate was shut counted as a repair that never
    # worked, so thirteen stories were judged a bug and left for the owner
    # after their stop had reopened, with no button anywhere to free them.
    # The same holds for the short Yahoo proof of access: the job renews it
    # when it runs, so stops that happened before that worked prove nothing.
    gated = job.reason in GATES or job.reason == "provider_grant_changed"
    if failure_ledger.hopeless(known, job) and not forgiven and not gated:
        # Repairs have never fixed this failure: it is a bug, not bad luck.
        return "owner"
    if not _due(job, now, None if forgiven else known):
        return "waiting"
    if paid:
        try:
            await require_actor(db, job)
        except Held as exc:
            # The Yahoo sign-in was checked above; what is left of this code is
            # the five-minute proof of access, which the job renews when it runs.
            if exc.code != "provider_grant_changed":
                return "owner"
        probing = json.loads(control.breakers_json).get(job.feature, {}).get("probing")
        limit = 1 if probing else PAID_RESUMES_PER_FEATURE
        queued = await db.scalar(select(GenerationOperation.id).where(
            GenerationOperation.kind == "generation", GenerationOperation.feature == job.feature,
            GenerationOperation.state.in_(("queued", "running"))).limit(1))
        if budget.get(job.feature, 0) >= limit or (probing and queued):
            return "waiting"
        budget[job.feature] = budget.get(job.feature, 0) + 1
    await administration.job_action(db, job.id, SimpleNamespace(action="resume",
        expected_generation=job.generation, expected_state=job.state,
        reason="Self-repair: continue within the original allowance"), ACTOR)
    job.retry_count += 1
    job.next_attempt_at = 0
    await failure_ledger.repair_started(db, job)
    return "repaired"


async def log_unpriced(db, job_id: str):
    """Say which part of a response the app could not price, never its content.

    A request whose price is unknown stays with the owner, because guessing a
    charge is how a spending limit stops meaning anything. The cause is always
    a field the price rules do not know, and nothing recorded which one.
    """
    from app.services.generation.models import ProviderAttempt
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


_reported: set = set()


async def sweep(db, now: int | None = None) -> dict:
    now = stamp() if now is None else now
    control = await lock_control(db)
    probed = await probe_breakers(db, control, now)
    from app.services.generation.registry import activate_verified
    for series_id in await activate_verified(db):
        log.info("self-repair switched on league series=%s", series_id)
    from app.services.recap_video.corrections import restore_inventory_withdrawals
    restored = await restore_inventory_withdrawals(db)
    if restored:
        log.info("self-repair restored %s recap weeks withdrawn for late-collected earlier weeks", restored)
    from app.services.recap_video import video_scope
    try:
        async with db.begin_nested():
            videos = await video_scope.apply(db)
    except (Held, Conflict, ValueError) as exc:
        videos = {}
        log.warning("self-repair could not set up the video leagues: %s", exc)
    jobs = (await db.scalars(select(GenerationOperation).where(
        GenerationOperation.state.in_(("held", "needs_attention")))
        .order_by(GenerationOperation.created_at).limit(200))).all()
    counts = {"repaired": 0, "cleared": 0, "waiting": 0, "owner": 0, "reconnect": 0}
    budget: dict = {}
    needs: dict = {}
    for job in jobs:
        ident, before = job.id, (job.state, job.reason)
        try:
            async with db.begin_nested():
                outcome = await repair_job(db, job, control, now, budget)
        except (Held, Conflict, ValueError) as exc:
            log.info("self-repair left operation=%s for the owner: %s", ident, exc)
            outcome = "owner"
        except Exception:
            log.exception("self-repair could not assess operation=%s", ident)
            outcome = "owner"
        counts[outcome] += 1
        if outcome == "owner":
            needs["job:" + ident] = owner_alert.describe(job.feature or "", before[1])
            if ident not in _reported:
                # Once per job per process: the reason a review session reads.
                _reported.add(ident)
                log.info("self-repair owner operation=%s kind=%s feature=%s league=%s was=%s/%s "
                         "retries=%s fingerprint=%s", ident, job.kind, job.feature, job.league_id,
                         *before, job.retry_count, job.failure_fingerprint)
                if before[1] == "pricing_unknown":
                    await log_unpriced(db, ident)
        if outcome in ("repaired", "cleared"):
            log.info("self-repair %s operation=%s kind=%s feature=%s was=%s/%s",
                     outcome, ident, job.kind, job.feature, *before)
    for feature, item in json.loads(control.breakers_json).items():
        if item.get("open") and item.get("probes", 0) >= len(PROBE_DELAYS):
            label = owner_alert.LABELS.get(feature, feature)
            needs["stop:" + feature] = f"{label}: safety stop still closed after every self-test"
    for league in await leagues_needing_reconnect(db):
        needs["reconnect:" + league["league_id"]] = f"{league['name']}: a member needs to reconnect Yahoo"
    result = {**counts, "probed": probed, "checked_at": now, "videos": videos,
              "problems": await failure_ledger.top(db)}
    STATUS.clear()
    STATUS.update(result)
    if counts["repaired"] or counts["cleared"] or probed:
        log.info("self-repair sweep %s", result)
    return {**result, "needs_owner": needs}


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
