from app.services.generation.recap_models import ProviderAccountControl
"""Budget obligations persist across cancellation, revisions and billing windows."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.services.generation import recap_budget as budget
from app.services.generation.models import LeagueSeries
from app.services.generation.store import Conflict, Held


def at(value):
    return int(datetime.fromisoformat(value).replace(tzinfo=ZoneInfo("America/Denver")).timestamp())


NOW = at("2026-10-09T12:00:00")


def allocation(amount=2_000_000, key="voice", category="video"):
    return dict(key=key, category=category, max_microusd=amount,
                rate_snapshot={"version": "qualified-test", "unit": "microusd"}, operation_id="")


async def seed(maker):
    async with maker.begin() as db:
        db.add(LeagueSeries(id="series"))


async def month(db, now=NOW):
    return (await budget._app_balance(db, await budget._obligations(db), now))["balance"]


async def limit(db, dollars):
    from app.repositories.app_settings import set_monthly_budget
    await set_monthly_budget(db, dollars)


def test_unknown_reservations_are_not_free_budget():
    # Mutation: subtract known only and ignore reserved exposure.
    assert budget.remaining_microusd(3_000_000, 1_000_000, 1_500_000) == 500_000
    assert budget.remaining_microusd(3_000_000, 2_000_000, 1_500_000) == 0


def test_pricing_bound_includes_serialization_tools_and_all_calls():
    # Mutation: use chars/4, omit tool schemas, or reserve only first draft.
    from app.services.generation.accounting import bounded_plan, pricing, request_ceiling
    from app.services.generation.policy import Policy
    from tests.test_generation_gateway import REQUEST
    from sleeper_dynasty.llm.recap_writer import REVIEW_TOOL
    request = {**REQUEST, "tools": [REVIEW_TOOL], "tool_choice": {"type": "tool", "name": REVIEW_TOOL["name"]}}
    assert request_ceiling(request, pricing(request["model"])) > len(json.dumps(request))
    policy = Policy().model_dump()["features"]["analyst"]
    plan = bounded_plan("op", "analyst", policy, policy, 4)
    assert len(plan) == 4
    assert all(a["max_microusd"] >= policy["max_prompt_chars"] * 3 + policy["max_tokens"] * 15 for a in plan)
    with pytest.raises(Held, match="request_option_unregistered"):
        request_ceiling({**REQUEST, "messages": [{"role": "user", "content": [{"type": "image", "source": {}}]}]}, pricing(request["model"]))


@pytest.mark.asyncio
async def test_duplicate_plan_idempotent_changed_payload_conflicts(maker):
    # Mutation: key replay bypasses immutable payload comparison.
    await seed(maker)
    async with maker.begin() as db:
        one = await budget.reserve_plan(db, "episode", "series", "first", [allocation()], NOW)
        assert await budget.reserve_plan(db, "episode", "series", "first", [allocation()], NOW) == one
        with pytest.raises(Conflict):
            await budget.reserve_plan(db, "episode", "series", "first", [allocation(1)], NOW)
        assert (await month(db))["reserved_microusd"] == 2_000_000


@pytest.mark.asyncio
async def test_the_monthly_limit_covers_every_kind_of_request(maker):
    # Mutation: count one kind of work only, or let a second recap start over.
    await seed(maker)
    async with maker.begin() as db:
        await limit(db, 5.0)
        await budget.reserve_plan(db, "episode", "series", "written", [allocation(3_000_000, category="written")], NOW)
        await budget.reserve_plan(db, "episode", "series", "video", [allocation()], NOW)
        with pytest.raises(Held, match="monthly_limit_reached"):
            await budget.reserve_plan(db, "another-episode", "series", "correction", [allocation(1)], NOW)


@pytest.mark.asyncio
async def test_unknown_carries_forward_then_late_settlement_stays_in_original_month(maker):
    # Mutation: rollover or cancellation releases unknown; late receipt moves invoice month.
    from app.services.generation.recap_models import RecapBudgetAllocation
    await seed(maker)
    async with maker.begin() as db:
        await budget.reserve_plan(db, "episode", "series", "first", [allocation()], at("2026-09-30T12:00:00"))
        row = await db.scalar(select(RecapBudgetAllocation))
        await budget.settle_allocation(db, row.id, None, {"state": "cancelled_unknown"})
        balance = await month(db)
        assert balance["reserved_microusd"] == 0
        assert balance["carry_forward_microusd"] == 2_000_000
        assert balance["uncertain_microusd"] == 2_000_000  # Subset of reserved + carry, not an extra charge.
        assert balance["remaining_microusd"] == 48_000_000
        await budget.settle_allocation(db, row.id, 750_000, {"receipt": "late"})
        await budget.settle_allocation(db, row.id, 750_000, {"receipt": "late"})
        with pytest.raises(Conflict):
            await budget.settle_allocation(db, row.id, 1, {"receipt": "changed"})
        balance = await month(db)
        assert [balance[k] for k in ("carry_forward_microusd", "known_microusd", "uncertain_microusd")] == [0, 0, 0]
        assert (await month(db, at("2026-09-30T12:00:00")))["known_microusd"] == 750_000


@pytest.mark.asyncio
async def test_real_collector_payload_binds_episode_across_article_revisions(maker, tmp_path):
    # Mutation: expect invented period_id field instead of real collect_analyst envelope.
    from app.services.analyst_store import AnalystEdition, AnalystStore
    from app.services.generation.models import GenerationCandidate, GenerationOperation
    from app.services.generation.planner import collect_analyst
    from app.services.generation.store import dump
    await seed(maker)
    store = AnalystStore(tmp_path)
    edition = AnalystEdition(season=2026, week=4, edition_type="results", markdown="private results", facts={},
        league_name="Synthetic", generated_at="2026-10-09T12:00:00+00:00", model="results")
    root = store.league_dir("synthetic")
    root.mkdir(parents=True)
    (root / "2026-week-04.json").write_text(edition.model_dump_json())
    async with maker.begin() as db:
        await collect_analyst(db, "synthetic", "series", tmp_path)
        candidate = await db.scalar(select(GenerationCandidate))
        assert candidate is not None
        job = GenerationOperation(series_id="series", feature="analyst", payload_json=candidate.payload_json)
        original = budget.operation_episode(job)
        payload = json.loads(job.payload_json)
        payload["edition"]["revision"] = 2
        job.payload_json = dump(payload)
        assert budget.operation_episode(job) == original == budget.episode_identity("series", 2026, "4")


@pytest.fixture(autouse=True)
def owner_allowlist(monkeypatch):
    monkeypatch.setenv("TRADE_GRADER_ADMIN_EMAILS", "owner@test.local")


async def analyst_job(maker):
    from app.services.generation.models import GenerationOperation
    from app.services.generation.store import dump
    from tests.test_generation_gateway import seed_job
    await seed_job(maker)
    from app.services.generation.models import LeagueSeason
    from app.services.recap_video.contracts import EpisodeKey
    from app.services.recap_video.readiness import competitive_digest, observe_period
    from tests.test_recap_readiness import snapshot
    async with maker.begin() as db:
        (await db.get(LeagueSeason, "synthetic")).latest_week = 4
        for seen in (1000, 4600):
            await observe_period(db, EpisodeKey("series", 2026, "4"), snapshot(), seen)
        job = await db.get(GenerationOperation, "job")
        job.feature = "analyst"
        job.max_calls = 4
        job.payload_json = dump({"season": 2026, "week": 4, "recap_facts_digest": competitive_digest(snapshot()),
            "edition": {"season": 2026, "week": 4, "revision": 1}})


@pytest.mark.asyncio
async def test_complete_written_plan_reserved_before_first_paid_request_and_revalidated(maker):
    # Mutation: reserve draft only, or ignore reduced policy before second dispatch.
    from app.services.generation.gateway import Gateway
    from app.services.generation.recap_models import RecapBudgetAllocation
    from tests.test_generation_gateway import BODY, REQUEST, FakeTransport
    await analyst_job(maker)
    request = {**REQUEST, "model": "claude-sonnet-4-6"}
    transport = FakeTransport(body=json.dumps({**BODY, "model": request["model"]}))
    gateway = Gateway(maker, transport, epoch="test-epoch")
    await gateway.invoke("job", 1, 1, request)
    async with maker.begin() as db:
        rows = list((await db.scalars(select(RecapBudgetAllocation))).all())
        assert len(rows) == 4
        assert sum(row.outstanding_microusd > 0 for row in rows) == 3
        await limit(db, 0.000001)  # lowered while the recap was being written
    with pytest.raises(Held, match="monthly_limit_reached"):
        await gateway.invoke("job", 1, 2, request)
    assert transport.sends == 1


@pytest.mark.asyncio
async def test_a_recap_that_does_not_fit_the_month_is_not_started(maker):
    # Mutation: purchase first draft before confirming all four calls fit.
    from app.services.generation.gateway import Gateway
    from tests.test_generation_gateway import REQUEST, FakeTransport
    await analyst_job(maker)
    async with maker.begin() as db:
        await limit(db, 0.2)
    transport = FakeTransport()
    with pytest.raises(Held, match="monthly_limit_reached"):
        await Gateway(maker, transport, epoch="test-epoch").invoke("job", 1, 1, {**REQUEST, "model": "claude-sonnet-4-6"})
    assert transport.sends == 0


@pytest.mark.asyncio
async def test_cancel_retains_sent_exposure_and_releases_only_future_calls(maker):
    # Mutation: cancellation releases every reservation including sent unknown requests.
    from app.services.generation.commands import cancel
    from app.services.generation.gateway import Gateway
    from app.services.generation.recap_models import RecapBudgetAllocation
    from tests.test_generation_gateway import REQUEST, FakeTransport
    await analyst_job(maker)
    with pytest.raises(Held, match="provider_outcome_unknown"):
        await Gateway(maker, FakeTransport(lost=True), epoch="test-epoch").invoke(
            "job", 1, 1, {**REQUEST, "model": "claude-sonnet-4-6"})
    async with maker.begin() as db:
        await cancel(db, "job", "owner", "Cancel uncertain work")
        rows = list((await db.scalars(select(RecapBudgetAllocation))).all())
        sent = next(row for row in rows if row.attempt_id)
        assert sent.actual_microusd is None and sent.outstanding_microusd == sent.max_microusd
        assert all(row.actual_microusd == 0 and row.outstanding_microusd == 0 for row in rows if not row.attempt_id)
        # The lost request is charged at its ceiling. The recap can be written again.
        await budget.reserve_plan(db, budget.episode_identity("series", 2026, "4"), "series", "again",
                                  [allocation(1, category="written")], NOW)


@pytest.mark.asyncio
async def test_backfill_keeps_known_receipt_single_count_and_unknown_cancelled_visible(maker):
    # Mutation: add old receipt and its backfilled allocation twice; cancelled unknown becomes zero.
    from app.services.generation.accounting import pricing
    from app.services.generation.models import GenerationOperation, ProviderAttempt
    from app.services.generation.store import dump
    from tests.test_generation_gateway import REQUEST
    await analyst_job(maker)
    async with maker.begin() as db:
        job = await db.get(GenerationOperation, "job")
        job.state = "cancelled"
        db.add(ProviderAttempt(id="known", operation_id="job", stage=1, generation=1,
            model=REQUEST["model"], request_digest="one", request_json=dump(REQUEST), pricing_json=dump(pricing(REQUEST["model"])),
            cost_microusd=200_000, usage_state="known", state="received", created_at=NOW))
        db.add(ProviderAttempt(id="unknown", operation_id="job", stage=2, generation=1,
            model=REQUEST["model"], request_digest="two", request_json="{}", pricing_json="{}", state="unknown", created_at=NOW))
        before = await month(db)
        await budget.backfill_written(db, "series")
        await budget.backfill_written(db, "series")
        after = await month(db)
        assert before == after
        assert after["known_microusd"] == 200_000
        # Nothing says what the lost one cost, so a fixed amount is charged.
        assert after["unbounded_unknown_count"] == 1
        assert after["reserved_microusd"] == budget.UNKNOWN_CHARGE


@pytest.mark.asyncio
async def test_a_dearer_answer_is_recorded_at_its_real_cost_and_nothing_stops(maker):
    # Mutation: clamp actual costs to reservation or stop everything over one estimate.
    from app.services.generation.gateway import Gateway
    from app.services.generation.recap_models import RecapBudgetAllocation
    from tests.test_generation_gateway import BODY, REQUEST, FakeTransport, seed_job
    await seed_job(maker)
    body = {**BODY, "usage": {"input_tokens": 100_000, "output_tokens": 5}}
    transport = FakeTransport(body=json.dumps(body))
    gateway = Gateway(maker, transport, epoch="test-epoch")
    await gateway.invoke("job", 1, 1, REQUEST)
    async with maker() as db:
        row = await db.scalar(select(RecapBudgetAllocation))
        assert row.actual_microusd == 100_025 and row.state == "overrun"
        assert (await db.get(ProviderAccountControl, ("anthropic", "primary"))).cooldown_until == 0
    await gateway.invoke("job", 1, 2, REQUEST)
    assert transport.sends == 2


def test_narration_uses_final_characters_and_all_authorized_chunks():
    # Mutation: use script estimates instead of submitted chunks or omit replacements.
    from app.services.generation.accounting import narration_allocations
    rate = dict(provider="qualified", product="tts", version="v1", currency="USD",
                unit="character", microusd_per_character="80", evidence="account-qualified")
    allocations = narration_allocations("op", ["a" * 2000, "b" * 123], rate, replacements=1)
    assert len(allocations) == 4
    assert sum(a["max_microusd"] for a in allocations) == 2 * 2123 * 80
    with pytest.raises(Held, match="pricing_unknown"):
        narration_allocations("op", ["text"], {**rate, "voice_adjustment": "unknown"})


def test_unknown_receipt_rate_dimensions_remain_unpriced():
    # Mutation: price familiar token fields while silently dropping a new billed dimension.
    from app.services.generation.accounting import price_usage, pricing
    from tests.test_generation_gateway import BODY, REQUEST
    body = {**BODY, "usage": {**BODY["usage"], "new_paid_dimension": 10}}
    state, _, amount = price_usage(body, pricing(REQUEST["model"]))
    assert state == "pricing_unknown" and amount is None


@pytest.mark.asyncio
async def test_current_model_authority_rechecked_before_dispatch(maker):
    # Mutation: current policy model change does not revoke old saved model permission.
    from app.services.generation.gateway import Gateway
    from app.services.generation.models import GenerationPolicy
    from app.services.generation.store import dump
    from tests.test_generation_gateway import REQUEST, FakeTransport, seed_job
    await seed_job(maker)
    async with maker.begin() as db:
        (await db.get(GenerationPolicy, "app")).value_json = dump({"paused": False,
            "features": {"trade_story": {"model": "claude-sonnet-4-6"}}})
    transport = FakeTransport()
    with pytest.raises(Held, match="request_model_changed"):
        await Gateway(maker, transport, epoch="test-epoch").invoke("job", 1, 1, REQUEST)
    assert transport.sends == 0


@pytest.mark.asyncio
async def test_historical_view_uses_requested_month_for_legacy_spend(maker, tmp_path, monkeypatch):
    # Mutation: app balance reads wall-clock legacy spend despite caller's month window.
    from sleeper_dynasty.llm.cost_store import LlmCostStore
    from app.services.generation.store import dump
    await seed(maker)
    monkeypatch.setenv("TRADE_GRADER_CACHE_DIR", str(tmp_path))
    store = LlmCostStore(tmp_path)
    store.record(model="claude-haiku-4-5-20251001", writer="trade_story", league_id="synthetic",
                 input_tokens=1, output_tokens=0)
    records = store.read_all()
    assert len(records) == 1
    # Use existing store output format, changing only the timestamp for a fixed window.
    path = tmp_path / "llm_costs.jsonl"
    path.write_text(dump({**records[0], "ts": "2020-02-12T12:00:00+00:00", "cost_usd": 1.25}) + "\n")
    async with maker() as db:
        assert (await month(db, at("2020-02-12T12:00:00")))["known_microusd"] == 1_250_000


@pytest.mark.parametrize("nested", [
    {"cache_creation": {"ephemeral_24h_input_tokens": 1}},
    {"cache_creation": {"ephemeral_5m_input_tokens": 0, "unknown_dimension": 0}},
    {"server_tool_use": {"unqualified_tool": 0}},
])
def test_unknown_nested_rate_dimensions_remain_unpriced(nested):
    # Mutation: validate top-level usage keys but silently ignore nested rate dimensions.
    from app.services.generation.accounting import price_usage, pricing
    from tests.test_generation_gateway import BODY, REQUEST
    state, _, amount = price_usage({**BODY, "usage": {**BODY["usage"], **nested}}, pricing(REQUEST["model"]))
    assert state == "pricing_unknown" and amount is None


@pytest.mark.parametrize("invalid", [False, [], "invalid", 0])
@pytest.mark.parametrize("field", ["cache_creation", "server_tool_use", "cache_creation_input_tokens"])
def test_malformed_metered_usage_is_not_silently_zero(field, invalid):
    # Mutation: falsy malformed usage falls through `value or {}` / `value or 0`.
    from app.services.generation.accounting import price_usage, pricing
    from tests.test_generation_gateway import BODY, REQUEST
    state, _, amount = price_usage({**BODY, "usage": {**BODY["usage"], field: invalid}}, pricing(REQUEST["model"]))
    if field == "cache_creation_input_tokens" and type(invalid) is int:
        assert state == "known" and amount == 35  # Actual zero token counts remain valid.
    else:
        assert state == "unknown" and amount is None
