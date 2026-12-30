"""A durable worker owns refresh and generation; browser connections only observe."""
import asyncio
import contextlib
import json
import logging
import time
import uuid

from sqlalchemy import func, select

from app.db.models import User
from app.services.generation.candidate_status import completed_candidate_keys
from app.services.generation.commands import (
    LEASE_SECONDS,
    attention,
    authorize_candidate,
    claim_operation,
    require_actor,
    require_owner,
)
from app.services.generation.gateway import Gateway
from app.services.generation.models import (
    ArtifactHead,
    GenerationCandidate,
    GenerationOperation,
    LeagueSeason,
    stamp,
)
from app.services.generation.store import (
    Held,
    OwnershipLost,
    digest,
    dump,
    lock_control,
    resolve_policy,
)
from app.services.generation.transport import AnthropicTransport

log = logging.getLogger(__name__)

# How often an idle worker looks for video work. One pass holds the global
# generation lock for seconds; at every 5-second cycle that made unrelated
# claims wait 2 to 5 seconds and kept the API and Postgres busy all day.
MEDIA_IDLE_SECONDS = 30

BUSY = ("concurrency_busy", "series_concurrency_busy", "provider_cooldown", "worker_draining",
        "provider_unavailable", "provider_key_missing")
_not_written: dict[str, str] = {}


def note_not_written(candidate, reason):
    """Say once per reason why ready content is not being written.

    Both places that turn a candidate away were silent, so a week with no
    recap left nothing behind that explained it.
    """
    if _not_written.get(candidate.key) == reason:
        return
    if len(_not_written) >= 2000:
        _not_written.clear()
    _not_written[candidate.key] = reason
    log.info("automatic writing waits feature=%s league=%s event=%s reason=%s",
             candidate.feature, candidate.league_id, candidate.event, reason)


async def automatic_candidates(db, *, rotate=False):
    """Share eligibility between free authorization preflight and locked admission."""
    candidates = (await db.scalars(select(GenerationCandidate).where(
            GenerationCandidate.hold == "", GenerationCandidate.eligible_at > 0,
            GenerationCandidate.eligible_at <= stamp()
        ).order_by(GenerationCandidate.eligible_at, GenerationCandidate.key).limit(100))).all()
    completed = await completed_candidate_keys(db, candidates)
    eligible = []
    for candidate in candidates:
        # Manual catch-up and legacy imports can complete the same event
        # without an automatic authorization key. Never buy that event again.
        if candidate.key in completed:
            if rotate:
                candidate.eligible_at = 0
            continue
        # Rotate bounded scans so paused/manual subjects cannot starve later leagues.
        if rotate:
            candidate.eligible_at = stamp() + 60
        policy = await resolve_policy(db, candidate.series_id)
        feature = policy["policy"]["features"][candidate.feature]
        if policy["blocked_by"] or feature["paused"] or feature["mode"] != "automatic":
            continue
        from app.services.generation.planner import automatic_eligibility
        season = await db.get(LeagueSeason, candidate.league_id)
        refused = "league_season_missing" if not season else await automatic_eligibility(
            db, season, candidate.feature, json.loads(candidate.payload_json), stamp())
        if refused:
            note_not_written(candidate, refused)
            continue
        # A paid narrative is generated once per semantic event. Refreshes,
        # model changes and prompt edits never create a new authorization.
        key = "automatic:" + digest([candidate.subject, candidate.event])
        # Every closed attempt earns exactly one new key, whatever closed it.
        # An old reason must not leave a finished week without its recap.
        # Self-repair bounds how often it closes one (MAX_WRITES, MAX_CLOSED).
        rewrites = await db.scalar(select(func.count()).select_from(GenerationOperation).where(
            GenerationOperation.subject == candidate.subject, GenerationOperation.state == "cancelled",
            GenerationOperation.kind == "generation"))
        if rewrites:
            key += f":rewrite{rewrites}"
        if await db.scalar(select(GenerationOperation.id).where(GenerationOperation.authorization_key == key)):
            if rotate:
                candidate.eligible_at = 0
            continue
        head = await db.get(ArtifactHead, candidate.subject)
        if head and candidate.feature == "trade_story":
            if rotate:
                candidate.eligible_at = 0
            continue
        eligible.append((candidate, key))
    return eligible


async def admit_automatic(maker):
    from app.config import get_settings
    from app.db.models import LeagueMembership, YahooConnection
    from app.services.generation.yahoo_authorization import (
        renew_automatic_grants,
    )

    async with maker() as db:
        candidates = await automatic_candidates(db)
    renewed = await renew_automatic_grants(maker, candidates)
    async with maker.begin() as db:
        await lock_control(db)
        for candidate, key in await automatic_candidates(db, rotate=True):
            # Automatic generation runs as an explicit current owner principal.
            owners = (await db.scalars(select(User).where(User.is_admin.is_(True),
                User.email.in_(get_settings().admin_email_list)))).all()
            for owner in owners:
                if ".l." in candidate.league_id and not await db.scalar(select(
                        LeagueMembership.id).where(LeagueMembership.user_id == owner.id,
                            LeagueMembership.league_id == candidate.league_id)):
                    continue
                if ".l." in candidate.league_id:
                    connection = await db.get(YahooConnection, owner.id)
                    if (not connection or renewed.get((candidate.key, candidate.digest, owner.id))
                            != connection.generation):
                        continue
                try:
                    await authorize_candidate(db, candidate.key, actor_id=owner.id, actor_kind="scheduler",
                        reason="Automatic generation for a new eligible event", authorization_key=key)
                    candidate.eligible_at = 0
                    break
                except Held as exc:
                    note_not_written(candidate, exc.code)
                    continue


class Worker:
    def __init__(self, maker, cache_dir, *, transport=None, epoch="", stop_event=None,
                 media_idle_seconds=0, isolate_refresh=False):
        self.maker, self.cache_dir = maker, cache_dir
        self.media_idle_seconds, self.isolate_refresh = media_idle_seconds, isolate_refresh
        self._media_due = 0.0
        self.id = str(uuid.uuid4())
        self.gateway = Gateway(maker, transport or AnthropicTransport(), epoch=epoch,
                               stop_event=stop_event)

    async def heartbeat(self, job):
        while True:
            await asyncio.sleep(30)
            async with self.maker.begin() as db:
                await lock_control(db)
                row = await require_owner(db, job.id, job.generation)
                row.lease_until = stamp() + LEASE_SECONDS

    @contextlib.asynccontextmanager
    async def fence(self, job):
        async with self.maker.begin() as db:
            await lock_control(db)
            await require_owner(db, job.id, job.generation)
            await require_actor(db, job)
            yield db

    async def refresh(self, job):
        from app.services.platform_client import connected_client
        from app.services.refresh_service import refresh_league
        async with self.maker() as db:
            await require_actor(db, job)
            client = await connected_client(job.league_id, db=db, user_id=job.actor_id)
        async def progress(stage, message, **extra):
            async with self.fence(job) as db:
                row = await db.get(GenerationOperation, job.id)
                row.progress_json = dump({"stage": stage, "message": message, **extra})
                row.updated_at = stamp()
        try:
            if job.kind == "analyst_refresh":
                from types import SimpleNamespace

                from app.services.analyst import generate_analyst
                from app.services.generation.planner import collect_analyst
                await generate_analyst(client, SimpleNamespace(league_id=job.league_id), self.cache_dir,
                    skip_llm=True, publication_fence=lambda: self.fence(job),force_recap_observation=job.actor_kind != 'scheduler')
                async with self.fence(job) as db:
                    season = await db.get(LeagueSeason, job.league_id)
                    if season:
                        await collect_analyst(db, job.league_id, season.series_id, self.cache_dir)
            else:
                await refresh_league(client, job.league_id, cache_dir=self.cache_dir,
                    progress_cb=progress, generation_fence=lambda: self.fence(job))
            async with self.fence(job) as db:
                from app.services.generation.commands import finish
                await finish(db, job.id, job.generation)
        finally:
            await client.close()
            # A refresh leaves most of its working memory free but still held by
            # this process, which is billed for it until the next deploy. Give
            # back what can be given back, whether the job succeeded or not.
            from app.services.memory import release_freed_memory
            release_freed_memory(f"{job.kind} {job.league_id}")

    async def tick(self):
        await self.gateway.reconcile_receipts()
        from app.services.generation.publication import drain
        await drain(self.maker, self.cache_dir, execution_role="api-projector")
        if time.monotonic() >= self._media_due:
            from app.services.recap_video.workflow import advance_media
            await advance_media(self.maker)
            # Counted from the end of the pass, so a slow one cannot run back to back.
            self._media_due = time.monotonic() + self.media_idle_seconds
        async with self.maker.begin() as db:
            job = await claim_operation(db, self.id)
        if job is None:
            return False
        try:
            return await self.execute(job)
        finally:
            # A finished script is what a video waits for. League checks can
            # wait for the next pass: eleven of them run back to back.
            if job.kind == "generation":
                self._media_due = 0.0

    async def execute(self, job):
        """Run one claimed job and record its outcome, whatever it is."""
        heartbeat = asyncio.create_task(self.heartbeat(job))
        publishing = False
        try:
            if job.kind == "refresh" and self.isolate_refresh:
                # The child records the outcome. Only its unexplained death
                # raises here, and is then recorded like any other failure.
                from app.services.generation.refresh_process import refresh_in_child
                await refresh_in_child(job.id, job.generation, cache_dir=self.cache_dir)
            elif job.kind != "generation":
                await self.refresh(job)
            else:
                from app.services.generation.artifacts import save_artifact
                from app.services.generation.features import generate
                result = await generate(job, self.gateway)
                publishing = True
                from app.services.generation.yahoo_authorization import (
                    renew_expired_grant,
                )
                await renew_expired_grant(self.maker, job.id, job.generation)
                async with self.maker.begin() as db:
                    await save_artifact(db, job.id, job.generation, result)
        except OwnershipLost:
            log.info("stale worker stopped operation=%s", job.id)
        except asyncio.CancelledError:
            async with self.maker.begin() as db:
                await lock_control(db)
                row = await db.get(GenerationOperation, job.id)
                if row.state == "running" and row.generation == job.generation:
                    row.state, row.reason = "held", "worker_shutdown"
                    row.generation += 1
            raise
        except Exception as exc:
            from app.services.generation.readiness import ResultsNotReady, defer_results
            code = exc.code if isinstance(exc, Held) else ("publication_failed" if publishing else "execution_failed")
            if isinstance(exc, ResultsNotReady):
                code = "results_not_ready"
            from app.services.generation.yahoo_backoff import (
                defer_refresh,
                throttle_error,
            )
            from app.services.generation.free_retry import defer_free_failure
            throttled = throttle_error(exc)
            if throttled:
                code = "yahoo_rate_limited"
            log.exception("operation stopped id=%s reason=%s", job.id, code)
            try:
                async with self.maker.begin() as db:
                    await lock_control(db)
                    row = await require_owner(db, job.id, job.generation)
                    if code not in (*BUSY, "results_not_ready", "yahoo_rate_limited"):
                        from app.services.generation.failure_ledger import record
                        try:
                            async with db.begin_nested():
                                await record(db, row, code, exc)
                        except Exception:
                            log.exception("failure could not be recorded operation=%s", job.id)
                    if isinstance(exc, ResultsNotReady) and await defer_results(db, row, exc):
                        pass
                    elif throttled and await defer_refresh(db, row, throttled):
                        pass
                    elif code in BUSY:
                        # Not a failure: the same step runs again when the
                        # writing service, or this worker, is free.
                        row.state, row.reason = "queued", code
                        row.next_attempt_at = stamp() + 60
                    elif code == "publication_failed" or isinstance(exc, Held) and code not in (
                            "provider_outcome_unknown", "response_invalid", "pricing_unknown",
                            "provider_rejected", "attempt_allowance_exhausted"):
                        row.state, row.reason = "held", code
                    elif code == "execution_failed" and await defer_free_failure(db, row, code, exc):
                        pass
                    else:
                        await attention(db, job.id, job.generation, code)
            except OwnershipLost:
                pass
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError, OwnershipLost):
                await heartbeat
        return True


async def worker_loop(cache_dir, *, stop_event=None):
    from app.config import get_settings
    from app.db.engine import get_sessionmaker
    stop_event = stop_event or asyncio.Event()
    worker = Worker(get_sessionmaker(), cache_dir, epoch=get_settings().generation_execution_epoch,
                    stop_event=stop_event, media_idle_seconds=MEDIA_IDLE_SECONDS,
                    isolate_refresh=get_settings().isolate_refresh)
    while not stop_event.is_set():
        try:
            from app.services.generation.self_repair import maybe_sweep
            await maybe_sweep(worker.maker)
            await admit_automatic(worker.maker)
            if stop_event.is_set():
                break
            worked = await worker.tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("generation worker cycle failed; work remains durable")
            worked = False
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=1 if worked else 5)
        except TimeoutError:
            pass
