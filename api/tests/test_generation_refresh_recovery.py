"""Free collection recovery stays explicit and cannot renew paid authorization."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, func, select

from app.db.models import LeagueMembership, YahooConnection, YahooLeagueGrant
from app.services.generation.administration import job_action
from app.services.generation.bulk_jobs import blocked_reason
from app.services.generation.commands import claim_operation, finish, submit_refresh
from app.services.generation.models import (
    GenerationAudit,
    GenerationControl,
    GenerationOperation,
    ProviderAttempt,
    stamp,
)
from app.services.generation.store import Conflict, Held
from app.services.generation.worker import Worker
from tests.test_generation_gateway import FakeTransport, seed_job


async def seed_refresh(maker, *, kind="refresh", state="needs_attention"):
    await seed_job(maker)
    async with maker.begin() as db:
        job = await db.get(GenerationOperation, "job")
        job.kind, job.feature, job.subject = kind, "", ""
        job.max_calls, job.calls = 0, 0
        job.state, job.reason = state, "execution_failed" if state == "needs_attention" else ""
        job.active_key = "refresh:synthetic"
        job.progress_json = '{"stage":"chain","message":"Previous attempt"}'


def retry_body(job):
    return SimpleNamespace(action="resume", expected_generation=job.generation,
        expected_state=job.state, reason="Scoring mapping repaired; retry data collection")


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["needs_attention", "held", "queued", "running"])
async def test_ordinary_refresh_is_independent_of_legacy_analyst_job(maker, state):
    # Mutation: shared league-only lookup makes a data request join analyst work.
    await seed_refresh(maker, kind="analyst_refresh", state=state)
    async with maker.begin() as db:
        analyst = await db.get(GenerationOperation, "job")
        analyst.created_at = stamp() - 10000
        ordinary = await submit_refresh(db, "synthetic", "owner", idempotency_key="ordinary")
        assert ordinary.id != analyst.id
        assert ordinary.kind == "refresh" and ordinary.state == "queued"
        assert ordinary.max_calls == ordinary.calls == 0
        repeated = await submit_refresh(db, "synthetic", "owner", kind="analyst_refresh")
        assert repeated.id == analyst.id and repeated.state == state
        assert (await submit_refresh(db, "synthetic", "owner", idempotency_key="ordinary")).id == ordinary.id


@pytest.mark.asyncio
async def test_resumed_analyst_and_ordinary_refresh_cannot_run_together(maker):
    # Mutation: removing free-running claim guard permits simultaneous cache writers.
    await seed_refresh(maker, kind="analyst_refresh")
    async with maker.begin() as db:
        analyst = await db.get(GenerationOperation, "job")
        ordinary = await submit_refresh(db, "synthetic", "owner")
        assert ordinary.id != analyst.id
        await job_action(db, analyst.id, retry_body(analyst), "owner")
        first = await claim_operation(db, "worker-one")
        assert first is not None
        assert await claim_operation(db, "worker-two") is None
        await finish(db, first.id, first.generation)
        second = await claim_operation(db, "worker-two")
        assert second is not None and second.id != first.id
        assert {first.id, second.id} == {analyst.id, ordinary.id}


@pytest.mark.asyncio
async def test_failed_refresh_retries_itself_without_review_or_paid_work(maker, tmp_path, monkeypatch):
    # A free refresh used to stop for review here, and the scheduler then joined
    # the stopped job forever: one upstream outage froze every league.
    await seed_refresh(maker, state="queued")
    client = SimpleNamespace(close=AsyncMock())
    connected = AsyncMock(return_value=client)
    monkeypatch.setattr("app.services.platform_client.connected_client", connected)
    build = AsyncMock(side_effect=RuntimeError("Scoring mapping needs repair"))
    monkeypatch.setattr("app.services.refresh_service.refresh_league", build)
    transport = FakeTransport()
    worker = Worker(maker, tmp_path, transport=transport, epoch="test-epoch")

    assert await worker.tick()
    assert not await worker.tick()  # The retry waits for its backoff; no hot loop.
    async with maker.begin() as db:
        waiting = await db.get(GenerationOperation, "job")
        assert (waiting.state, waiting.reason) == ("queued", "retrying_after_failure")
        assert waiting.retry_count == 1
        assert 0 < waiting.next_attempt_at - stamp() <= 900
        progress = json.loads(waiting.progress_json)
        assert progress["stage"] == "retrying" and "Scoring mapping needs repair" in progress["last_error"]
        generation = waiting.generation
        # A repeated member submission joins the waiting job; it does not jump the backoff.
        joined = await submit_refresh(db, "synthetic", "owner", idempotency_key="new-browser-request")
        assert joined.id == waiting.id and joined.next_attempt_at == waiting.next_attempt_at
        waiting.next_attempt_at = 0

    build.side_effect = None
    assert await worker.tick()
    assert not await worker.tick()
    assert build.await_count == 2
    assert transport.sends == 0
    async with maker() as db:
        job = await db.get(GenerationOperation, "job")
        assert job.state == "succeeded" and job.generation == generation + 1
        assert job.active_key is None and job.calls == job.max_calls == 0
        assert await db.scalar(select(func.count()).select_from(GenerationOperation)) == 1
        assert await db.scalar(select(func.count()).select_from(ProviderAttempt)) == 0
        audit = await db.scalar(select(GenerationAudit).where(
            GenerationAudit.action == "refresh_retry_scheduled"))
        assert audit.target == job.id


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["refresh", "analyst_refresh"])
async def test_failed_free_refresh_requires_individual_review_before_resume(maker, kind):
    await seed_refresh(maker, kind=kind)
    async with maker.begin() as db:
        job = await db.get(GenerationOperation, "job")
        control = await db.get(GenerationControl, "global")
        assert await blocked_reason(db, job, control) == "free_refresh_requires_individual_review"
        assert (await job_action(db, job.id, retry_body(job), "owner"))["state"] == "queued"


@pytest.mark.asyncio
@pytest.mark.parametrize("activity", ["allowance", "calls", "receipt"])
@pytest.mark.parametrize("state", ["held", "needs_attention"])
async def test_free_refresh_retry_never_reclassifies_paid_activity(maker, activity, state):
    await seed_refresh(maker, state=state)
    async with maker.begin() as db:
        job = await db.get(GenerationOperation, "job")
        if activity == "allowance":
            job.max_calls = 2
        elif activity == "calls":
            job.calls = 1
        else:
            db.add(ProviderAttempt(operation_id=job.id, stage=1, generation=job.generation,
                request_digest="saved", request_json="{}", model="saved", state="received"))
        await db.flush()
        control = await db.get(GenerationControl, "global")
        assert await blocked_reason(db, job, control) == (
            "free_refresh_requires_individual_review" if state == "needs_attention"
            else "data_refresh_has_provider_activity")
        with pytest.raises(Held, match="data_refresh_has_provider_activity"):
            await job_action(db, job.id, retry_body(job), "owner")
        assert job.state == state


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["held", "needs_attention"])
async def test_retry_rechecks_original_member_instead_of_using_the_admins_access(maker, state):
    await seed_refresh(maker, state=state)
    async with maker.begin() as db:
        await db.execute(delete(LeagueMembership))
        job = await db.get(GenerationOperation, "job")
        with pytest.raises(Held, match="membership_removed"):
            await job_action(db, job.id, retry_body(job), "different-admin")
        assert job.state == state and job.actor_id == "owner"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["held", "needs_attention"])
async def test_yahoo_retry_cannot_switch_to_a_new_connection_generation(maker, state):
    await seed_refresh(maker, state=state)
    league_id = "999.l.100000001"
    async with maker.begin() as db:
        job = await db.get(GenerationOperation, "job")
        job.league_id, job.active_key = league_id, "refresh:" + league_id
        job.connection_generation = "original-connection"
        db.add(LeagueMembership(user_id="owner", league_id=league_id))
        db.add(YahooConnection(user_id="owner", generation="replacement-connection",
            sealed_tokens="synthetic", expires_at=stamp() + 3600))
        db.add(YahooLeagueGrant(user_id="owner", league_id=league_id,
            generation="replacement-connection", expires_at=stamp() + 300))
        await db.flush()
        with pytest.raises(Held, match="provider_grant_changed"):
            await job_action(db, job.id, retry_body(job), "owner")
        assert job.state == state and job.connection_generation == "original-connection"
