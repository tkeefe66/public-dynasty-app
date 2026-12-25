import pytest
from app.services.generation.store import Held


@pytest.mark.asyncio
async def test_provider_accounts_fail_independently(maker):
    # Mutation: ElevenLabs auth failure becomes global/Anthropic hold.
    from app.services.generation.provider_control import account_control, record_failure, require_provider_ready
    from tests.test_generation_gateway import seed_job
    await seed_job(maker)
    async with maker.begin() as db:
        await account_control(db, "elevenlabs", "voice")
        await record_failure(db, "elevenlabs", "voice", 401, 100)
        with pytest.raises(Held, match="provider_cooldown"):
            await require_provider_ready(db, "elevenlabs", "voice", 100)
        await require_provider_ready(db, "anthropic", "primary", 100)
        await require_provider_ready(db, "elevenlabs", "other", 100)
        # A refused key is asked again after an hour. Nobody has to reset it.
        await require_provider_ready(db, "elevenlabs", "voice", 100 + 3600)


@pytest.mark.asyncio
async def test_cooldown_isolated_global_pause_blocks_both(maker, monkeypatch):
    # Mutation: ElevenLabs 429 cooldown blocks Anthropic; global pause only blocks prose.
    from app.services.generation.provider_control import record_failure, require_provider_ready
    from tests.test_generation_gateway import seed_job
    await seed_job(maker)
    async with maker.begin() as db:
        await record_failure(db, "elevenlabs", "primary", 429, 100, delay=90)
        with pytest.raises(Held, match="provider_cooldown"):
            await require_provider_ready(db, "elevenlabs", "primary", 150)
        await require_provider_ready(db, "anthropic", "primary", 150)
        monkeypatch.setenv("TRADE_GRADER_GENERATION_EMERGENCY_PAUSE", "true")
        for provider in ("anthropic", "elevenlabs"):
            with pytest.raises(Held, match="emergency_pause"):
                await require_provider_ready(db, provider, "primary", 200)


@pytest.mark.asyncio
async def test_anthropic_failure_does_not_hold_free_render(maker, tmp_path, monkeypatch):
    # Mutation: global provider status is part of free rendering eligibility.
    from tests.test_recap_workflow import seed_media
    from app.services.generation.provider_control import record_failure
    from app.services.recap_video.workflow import claim_stage
    from app.services.generation.models import stamp
    await seed_media(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        await record_failure(db, "anthropic", "primary", 401, stamp())
        assert await claim_stage(db, "renderer", {"render"}, stamp())


@pytest.mark.asyncio
async def test_other_provider_unknown_attempt_does_not_consume_anthropic_concurrency(maker):
    # Mutation: aggregate both providers' active attempts into Anthropic concurrency gate.
    from app.services.generation.recap_models import RecapProviderAttempt
    from app.services.generation.gateway import Gateway
    from tests.test_generation_gateway import REQUEST, FakeTransport, seed_job
    await seed_job(maker)
    async with maker.begin() as db:
        db.add(RecapProviderAttempt(stage_id="other-stage", episode_id="other-episode", series_id="other-series",
            operation_id="other-operation", provider="elevenlabs", account_key="primary", worker_id="narrator",
            generation=1, epoch="test-epoch", request_digest="request", request_json="{}", pricing_json="{}",
            authority_digest="authority", state="unknown"))
    transport = FakeTransport()
    await Gateway(maker, transport, epoch="test-epoch").invoke("job", 1, 1, REQUEST)
    assert transport.sends == 1
