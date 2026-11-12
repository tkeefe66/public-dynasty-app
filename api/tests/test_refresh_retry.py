"""A failed free refresh recovers without an administrator, within bounds."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.services.generation.commands import submit_refresh
from app.services.generation.models import GenerationOperation, ProviderAttempt, stamp
from app.services.generation.refresh_retry import (
    MAX_AUTOMATIC_RETRIES,
    RECLAIM_AFTER_SECONDS,
    RECONNECT_REASON,
)
from app.services.generation.worker import Worker
from tests.test_generation_gateway import FakeTransport
from tests.test_generation_refresh_recovery import seed_refresh


def _connected(monkeypatch, **kw):
    connect = AsyncMock(**(kw or {"return_value": SimpleNamespace(close=AsyncMock())}))
    monkeypatch.setattr("app.services.platform_client.connected_client", connect)
    return connect


@pytest.mark.asyncio
async def test_failed_refresh_retries_itself_then_parks(maker, tmp_path, monkeypatch):
    # Mutation: attention() on the first exception parks the league until a human clicks.
    await seed_refresh(maker, state="queued")
    _connected(monkeypatch)
    build = AsyncMock(side_effect=RuntimeError("provider hiccup"))
    monkeypatch.setattr("app.services.refresh_service.refresh_league", build)
    transport = FakeTransport()
    worker = Worker(maker, tmp_path, transport=transport, epoch="test-epoch")
    delays = []
    for attempt in range(1, MAX_AUTOMATIC_RETRIES + 1):
        assert await worker.tick()
        async with maker.begin() as db:
            job = await db.get(GenerationOperation, "job")
            assert (job.state, job.reason, job.retry_count) == ("queued", "execution_failed", attempt)
            delays.append(job.next_attempt_at - stamp())
        assert not await worker.tick()  # not due yet
        async with maker.begin() as db:
            (await db.get(GenerationOperation, "job")).next_attempt_at = 0
    assert delays == sorted(delays) and delays[0] >= 899 and delays[-1] >= 7199
    assert await worker.tick()
    async with maker() as db:
        job = await db.get(GenerationOperation, "job")
        assert (job.state, job.reason) == ("needs_attention", "execution_failed")
        assert job.calls == job.max_calls == transport.sends == 0
        assert await db.scalar(select(func.count()).select_from(ProviderAttempt)) == 0


@pytest.mark.asyncio
async def test_retry_succeeds_on_the_same_job(maker, tmp_path, monkeypatch):
    await seed_refresh(maker, state="queued")
    _connected(monkeypatch)
    build = AsyncMock(side_effect=RuntimeError("provider hiccup"))
    monkeypatch.setattr("app.services.refresh_service.refresh_league", build)
    worker = Worker(maker, tmp_path, transport=FakeTransport(), epoch="test-epoch")
    assert await worker.tick()
    async with maker.begin() as db:
        (await db.get(GenerationOperation, "job")).next_attempt_at = 0
    build.side_effect = None
    assert await worker.tick()
    async with maker() as db:
        assert (await db.get(GenerationOperation, "job")).state == "succeeded"
        assert await db.scalar(select(func.count()).select_from(GenerationOperation)) == 1


@pytest.mark.asyncio
async def test_paid_activity_is_never_retried_automatically(maker, tmp_path, monkeypatch):
    # Mutation: dropping the allowance guard lets a misclassified job loop.
    await seed_refresh(maker, state="queued")
    async with maker.begin() as db:
        (await db.get(GenerationOperation, "job")).max_calls = 1
    _connected(monkeypatch)
    monkeypatch.setattr("app.services.refresh_service.refresh_league",
                        AsyncMock(side_effect=RuntimeError("boom")))
    worker = Worker(maker, tmp_path, transport=FakeTransport(), epoch="test-epoch")
    assert await worker.tick()
    async with maker() as db:
        job = await db.get(GenerationOperation, "job")
        assert (job.state, job.retry_count) == ("needs_attention", 0)


@pytest.mark.asyncio
async def test_yahoo_credential_refusal_parks_with_reconnect_reason(maker, tmp_path, monkeypatch):
    # Mutation: retrying a refused credential burns the allowance and hides the cause.
    await seed_refresh(maker, state="queued")
    async with maker.begin() as db:
        job = await db.get(GenerationOperation, "job")
        job.league_id = "470.l.1"
    monkeypatch.setattr("app.services.generation.worker.Worker.refresh",
                        AsyncMock(side_effect=HTTPException(409, "Reconnect Yahoo.")))
    worker = Worker(maker, tmp_path, transport=FakeTransport(), epoch="test-epoch")
    assert await worker.tick()
    async with maker() as db:
        job = await db.get(GenerationOperation, "job")
        assert (job.state, job.reason, job.retry_count) == ("needs_attention", RECONNECT_REASON, 0)


@pytest.mark.asyncio
async def test_scheduler_reopens_a_parked_refresh_only_after_cooldown(maker):
    await seed_refresh(maker)
    async with maker.begin() as db:
        job = await db.get(GenerationOperation, "job")
        job.league_id, job.active_key = "synthetic", "refresh:refresh:synthetic"
        early = await submit_refresh(db, "synthetic", "owner", actor_kind="scheduler")
        assert early.id == "job" and early.state == "needs_attention"
        job.updated_at = stamp() - RECLAIM_AFTER_SECONDS - 1
        again = await submit_refresh(db, "synthetic", "owner", actor_kind="scheduler")
        assert again.id == "job" and (again.state, again.reason) == ("queued", "")
        assert await db.scalar(select(func.count()).select_from(GenerationOperation)) == 1


@pytest.mark.asyncio
async def test_parked_job_with_a_dead_authorization_is_replaced(maker):
    # Mutation: joining the parked job forever blocks a league after Yahoo is reconnected.
    from app.db.models import LeagueMembership
    await seed_refresh(maker)
    async with maker.begin() as db:
        db.add(LeagueMembership(user_id="owner", league_id="470.l.1"))
        job = await db.get(GenerationOperation, "job")
        job.league_id, job.active_key = "470.l.1", "refresh:refresh:470.l.1"
        job.connection_generation = "before-reconnect"
    async with maker.begin() as db:
        fresh = await submit_refresh(db, "470.l.1", "owner", actor_kind="scheduler")
        old = await db.get(GenerationOperation, "job")
        assert fresh.id != "job" and fresh.state == "queued"
        assert (old.state, old.active_key) == ("superseded", None)


@pytest.mark.asyncio
async def test_parked_refresh_becomes_one_help_item_and_mail_names_it(maker):
    from app.services.recap_monitor.collect import refresh_failures
    from app.services.recap_monitor.mail import message
    await seed_refresh(maker)
    items = await refresh_failures(maker)
    assert [(i["key"], i["status"], i["reason"], i["job_reason"]) for i in items] == [
        ("refresh:job", "help", "data_refresh_stopped", "execution_failed")]
    mail = message(items[0], "owner@test.local", "monitor@test.local")
    assert mail["text"].startswith("A league data refresh stopped")
    assert "last good build is still being shown" in mail["text"]
    async with maker.begin() as db:
        (await db.get(GenerationOperation, "job")).state = "queued"
    assert await refresh_failures(maker) == []
