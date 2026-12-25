from app.services.generation.recap_models import ProviderAccountControl
import json
from types import SimpleNamespace

import pytest
from app.services.generation.models import (
    GenerationCandidate,
    GenerationOperation,
    GenerationPolicy,
    LeagueSeason,
    LeagueSeries,
    stamp,
)
from app.services.generation.store import Held, digest, dump
from sqlalchemy import select

from tests.test_generation_gateway import BODY, REQUEST, FakeTransport, seed_job


@pytest.mark.asyncio
async def test_blocked_first_page_cannot_starve_other_automatic_candidates(maker):
    from app.services.generation.worker import admit_automatic
    await seed_job(maker)
    async with maker.begin() as db:
        (await db.get(GenerationPolicy,"app")).value_json = dump({"paused":False,
            "features":{"gm_rating_blurb":{"mode":"automatic"}}})
        (await db.get(LeagueSeason,"synthetic")).latest_week = 2
        for i in range(101):
            payload = {"facts":{}, "season":2026, "week":2, "event_at":stamp()}
            db.add(GenerationCandidate(key=f"candidate-{i:03d}",series_id="series",league_id="synthetic",
                feature="trade_story" if i < 100 else "gm_rating_blurb", subject=f"subject-{i}", event="week:2",
                payload_json=dump(payload),digest=digest(payload),eligible_at=stamp()-200,observed_at=i))
    await admit_automatic(maker)
    await admit_automatic(maker)
    async with maker() as db:
        assert await db.scalar(select(GenerationOperation.id).where(GenerationOperation.subject=="subject-100"))


def test_a_summary_of_an_old_season_is_older_content():
    # Mutation: let summaries of past seasons use the money kept for this month.
    from app.services.generation.planner import is_new
    series, season = SimpleNamespace(), SimpleNamespace(season=2026, latest_week=2)
    row = {"season": 2026, "week": 2}
    assert is_new(series, season, "gm_rating_blurb", {**row, "target": {"scope": "all"}}, stamp())
    assert not is_new(series, season, "gm_rating_blurb", {**row, "target": {"scope": "2023"}}, stamp())


@pytest.mark.asyncio
async def test_remove_and_readd_last_member_keeps_series_held(maker):
    from app.repositories import memberships
    await seed_job(maker)
    async with maker.begin() as db:
        await memberships.remove(db,user_id="owner",league_id="synthetic")
        await memberships.add(db,user_id="owner",league_id="synthetic")
        assert (await db.get(LeagueSeries,"series")).hold == "membership_removed"


@pytest.mark.asyncio
async def test_switching_writing_off_after_paid_validation_keeps_the_answer_unpublished(maker):
    from app.services.generation.artifacts import save_artifact
    from app.services.generation.features import generate
    from app.services.generation.gateway import Gateway

    from tests.test_generation_worker import prepare
    await prepare(maker)
    async with maker.begin() as db:
        job = await db.get(GenerationOperation,"job")
        job.state="running"
    transport=FakeTransport(body=json.dumps({**BODY,"content":[{"type":"text","text":json.dumps({"blurb":"Valid profile","highlights":{}})}]}))
    result=await generate(job,Gateway(maker,transport,epoch="test-epoch"))
    async with maker.begin() as db:
        (await db.get(GenerationPolicy,"app")).value_json=dump({"paused":True})
    async with maker.begin() as db:
        with pytest.raises(Held,match="app_paused"):
            await save_artifact(db,job.id,job.generation,result)
    assert transport.sends==1


@pytest.mark.asyncio
async def test_transport_has_no_hidden_retry_and_429_cooldown_is_shared(maker, monkeypatch):
    import httpx
    from app.services.generation.gateway import Gateway
    from app.services.generation.models import ProviderAttempt
    from app.services.generation.transport import AnthropicTransport
    await seed_job(maker)
    calls=[]
    retries=[]
    async def respond(request):
        calls.append(request)
        return httpx.Response(429,json={"error":{"type":"rate_limit_error"}},headers={"retry-after":"120"})
    def factory(**kwargs):
        retries.append(kwargs["retries"])
        return httpx.MockTransport(respond)
    monkeypatch.setenv("ANTHROPIC_API_KEY","synthetic-no-network-key")
    monkeypatch.setattr(httpx,"AsyncHTTPTransport",factory)
    gateway=Gateway(maker,AnthropicTransport(),epoch="test-epoch")
    with pytest.raises(Held,match="provider_rejected"):
        await gateway.invoke("job",1,1,REQUEST)
    with pytest.raises(Held,match="provider_cooldown"):
        await Gateway(maker,AnthropicTransport(),epoch="test-epoch").invoke("job",1,2,REQUEST)
    assert retries==[0] and len(calls)==1
    async with maker() as db:
        assert (await db.get(ProviderAccountControl, ("anthropic", "primary"))).cooldown_until>stamp()
        assert (await db.scalar(select(ProviderAttempt))).receipt_json


@pytest.mark.asyncio
async def test_exhausted_but_complete_checkpoint_can_resume_publication_without_purchase(maker, tmp_path):
    from app.services.generation.features import generate
    from app.services.generation.gateway import Gateway
    from app.services.generation.worker import Worker

    from tests.test_generation_worker import prepare
    await prepare(maker)
    async with maker.begin() as db:
        job=await db.get(GenerationOperation,"job")
        job.state,job.max_calls="running",1
    transport=FakeTransport(body=json.dumps({**BODY,"content":[{"type":"text","text":json.dumps({"blurb":"Valid","highlights":{}})}]}))
    await generate(job,Gateway(maker,transport,epoch="test-epoch"))
    async with maker.begin() as db:
        row=await db.get(GenerationOperation,"job")
        row.state="queued"  # what self-repair does with a paused job
    await Worker(maker,tmp_path,transport=transport,epoch="test-epoch").tick()
    assert transport.sends==1
    async with maker() as db:
        assert (await db.get(GenerationOperation,"job")).state=="succeeded"


@pytest.mark.asyncio
async def test_receipt_storage_failure_does_not_resend(maker, monkeypatch):
    from app.services.generation.gateway import Gateway
    await seed_job(maker)
    transport=FakeTransport()
    gateway=Gateway(maker,transport,epoch="test-epoch")
    async def unavailable(*args):
        raise RuntimeError("receipt storage unavailable")
    monkeypatch.setattr(gateway,"record_receipt",unavailable)
    with pytest.raises(Held,match="receipt_persistence_failed"):
        await gateway.invoke("job",1,1,REQUEST)
    with pytest.raises(Held,match="provider_outcome_unknown"):
        await Gateway(maker,transport,epoch="test-epoch").invoke("job",1,1,REQUEST)
    assert transport.sends==1


@pytest.mark.asyncio
async def test_an_answer_with_an_unknown_price_is_used_and_charged_at_its_ceiling(maker):
    # Mutation: throw the answer away, record no charge, or stop every other job.
    from app.services.generation.accounting import request_ceiling
    from app.services.generation.gateway import Gateway
    from app.services.generation.models import ProviderAttempt
    await seed_job(maker)
    transport=FakeTransport(body=json.dumps({**BODY,"model":"unregistered-provider-model"}))
    gateway=Gateway(maker,transport,epoch="test-epoch")
    assert (await gateway.invoke("job",1,1,REQUEST))["content"] == BODY["content"]
    async with maker() as db:
        row=await db.scalar(select(ProviderAttempt))
        assert row.receipt_json and row.usage_state == "known"
        assert row.cost_microusd == request_ceiling(REQUEST, json.loads(row.pricing_json))
        assert (await db.get(ProviderAccountControl, ("anthropic", "primary"))).cooldown_until == 0
    await gateway.invoke("job",1,2,REQUEST)
    assert transport.sends==2


@pytest.mark.asyncio
async def test_a_blurb_closed_for_rewriting_is_admitted_again_exactly_once(maker):
    # Mutation: keep one key per event and a failed blurb self-repair closed is
    # never written again, because the scheduler counts the closed job as bought.
    from app.services.generation.commands import REWRITE, cancel
    from app.services.generation.worker import admit_automatic, automatic_candidates
    await seed_job(maker)
    async with maker.begin() as db:
        (await db.get(GenerationPolicy, "app")).value_json = dump({"paused": False,
            "features": {"gm_rating_blurb": {"mode": "automatic"}}})
        (await db.get(LeagueSeason, "synthetic")).latest_week = 2
        payload = {"facts": {}, "season": 2026, "week": 2, "event_at": stamp()}
        db.add(GenerationCandidate(key="again", series_id="series", league_id="synthetic",
            feature="gm_rating_blurb", subject="blurb", event="week:2",
            payload_json=dump(payload), digest=digest(payload), eligible_at=stamp() - 200))
    await admit_automatic(maker)
    async def jobs():
        async with maker() as db:
            return (await db.scalars(select(GenerationOperation).where(
                GenerationOperation.subject == "blurb").order_by(GenerationOperation.created_at))).all()
    first = (await jobs())[0]
    async with maker.begin() as db:
        await cancel(db, first.id, "owner", "not wanted")   # an owner's cancel stays cancelled
        (await db.get(GenerationCandidate, "again")).eligible_at = stamp() - 200
    await admit_automatic(maker)
    assert len(await jobs()) == 1
    async with maker.begin() as db:
        (await db.get(GenerationOperation, first.id)).reason = REWRITE
        (await db.get(GenerationCandidate, "again")).eligible_at = stamp() - 200
    await admit_automatic(maker)
    rows = await jobs()
    assert [row.state for row in rows] == ["cancelled", "queued"]
    assert rows[1].authorization_key == rows[0].authorization_key + ":rewrite1"
    async with maker.begin() as db:
        (await db.get(GenerationCandidate, "again")).eligible_at = stamp() - 200
        assert not [c for c, _ in await automatic_candidates(db) if c.key == "again"]
