"""Free data collection heals itself; paid work keeps its explicit review."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.services.generation.commands import submit_refresh
from app.services.generation.free_retry import (
    MAX_DELAY,
    defer_free_failure,
    resume_parked,
    retry_delay,
)
from app.services.generation.models import (
    GenerationAudit,
    GenerationOperation,
    ProviderAttempt,
    stamp,
)
from app.services.generation.worker import Worker
from tests.test_generation_gateway import FakeTransport
from tests.test_generation_refresh_recovery import seed_refresh


def test_backoff_starts_at_fifteen_minutes_and_never_exceeds_the_refresh_cadence():
    assert [retry_delay(n) for n in (1, 2, 3, 4, 5)] == [900, 1800, 3600, 7200, MAX_DELAY]
    assert retry_delay(50) == MAX_DELAY == 3 * 3600
    assert retry_delay(0) == 900  # never a zero or negative wait


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["refresh", "analyst_refresh"])
async def test_scheduler_resumes_a_job_an_older_build_parked_for_review(maker, kind):
    # Production state on 2026-12-03: three leagues parked, nothing refreshing.
    await seed_refresh(maker, kind=kind)
    async with maker.begin() as db:
        parked = await db.get(GenerationOperation, "job")
        assert (parked.state, parked.reason) == ("needs_attention", "execution_failed")
        joined = await submit_refresh(db, "synthetic", "owner", actor_kind="scheduler", kind=kind)
        assert joined.id == "job"
        assert (joined.state, joined.reason) == ("queued", "retrying_after_failure")
        assert joined.next_attempt_at == 0
        assert await db.scalar(select(GenerationAudit.id).where(
            GenerationAudit.action == "refresh_auto_resumed"))


@pytest.mark.asyncio
async def test_a_member_request_does_not_resume_a_parked_job(maker):
    # Only the scheduler heals; a page load must not become a retry button.
    await seed_refresh(maker)
    async with maker.begin() as db:
        joined = await submit_refresh(db, "synthetic", "owner", idempotency_key="page-load")
        assert joined.id == "job" and joined.state == "needs_attention"


@pytest.mark.asyncio
@pytest.mark.parametrize("activity", ["allowance", "calls", "receipt"])
async def test_paid_activity_is_never_retried_or_resumed_automatically(maker, activity):
    await seed_refresh(maker)
    async with maker.begin() as db:
        job = await db.get(GenerationOperation, "job")
        if activity == "allowance":
            job.max_calls = 2
        elif activity == "calls":
            job.calls = 1
        else:
            db.add(ProviderAttempt(operation_id="job", stage=1, generation=job.generation,
                                   request_digest="saved", request_json="{}", model="saved-model",
                                   state="received"))
            await db.flush()
        assert not await resume_parked(db, job)
        assert not await defer_free_failure(db, job, "execution_failed")
        assert (job.state, job.reason) == ("needs_attention", "execution_failed")


@pytest.mark.asyncio
async def test_other_stop_reasons_still_wait_for_a_person(maker):
    await seed_refresh(maker)
    async with maker.begin() as db:
        job = await db.get(GenerationOperation, "job")
        job.reason = "provider_outcome_unknown"
        assert not await resume_parked(db, job)
        assert job.state == "needs_attention"


@pytest.mark.asyncio
async def test_repeated_failures_back_off_instead_of_stopping(maker, tmp_path, monkeypatch):
    await seed_refresh(maker, state="queued")
    monkeypatch.setattr("app.services.platform_client.connected_client",
                        AsyncMock(return_value=SimpleNamespace(close=AsyncMock())))
    monkeypatch.setattr("app.services.refresh_service.refresh_league",
                        AsyncMock(side_effect=RuntimeError("source refused the server")))
    worker = Worker(maker, tmp_path, transport=FakeTransport(), epoch="test-epoch")
    waits = []
    for _ in range(3):
        assert await worker.tick()
        async with maker.begin() as db:
            job = await db.get(GenerationOperation, "job")
            assert job.state == "queued"
            waits.append(job.next_attempt_at - stamp())
            job.next_attempt_at = 0
    assert waits[0] <= 900 < waits[1] <= 1800 < waits[2] <= 3600


@pytest.mark.asyncio
async def test_league_data_survives_a_weekly_analyst_collection_failure(tmp_path, monkeypatch):
    # The cache is written before Analyst collection runs. That later step
    # failing (ESPN refusing the server) must not fail the league refresh.
    from app.services.chain_cache import ChainCache
    from tests.test_refresh_service import _entry
    from app.services.refresh_service import refresh_league

    entry = _entry()
    monkeypatch.setattr("app.services.refresh_service.GraderService.run", AsyncMock(return_value=entry))
    monkeypatch.setattr("app.services.refresh_service._llm_over_budget", AsyncMock(return_value=True))
    monkeypatch.setattr("app.services.refresh_service._snapshot_ratings", AsyncMock())
    monkeypatch.setattr("app.services.player_context.collect_player_news", AsyncMock())
    failing = AsyncMock(side_effect=RuntimeError("recap_collection_failed: scoreboard:12:unavailable"))
    monkeypatch.setattr("app.services.analyst.generate_analyst", failing)

    result = await refresh_league(object(), "L", cache_dir=tmp_path)

    assert result is entry
    assert failing.await_count == 1
    assert ChainCache(cache_dir=tmp_path).read("L") is not None


@pytest.mark.asyncio
async def test_cancellation_still_propagates_through_the_analyst_step():
    import inspect

    from app.services import refresh_service
    source = inspect.getsource(refresh_service.refresh_league)
    guard = source.index("except asyncio.CancelledError")
    assert guard < source.index("except Exception", guard)
    assert asyncio.CancelledError.__mro__[1] is BaseException
