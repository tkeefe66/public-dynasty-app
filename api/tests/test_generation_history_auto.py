"""Older content is written without asking, from its share of the monthly limit."""
import pytest
from sqlalchemy import func, select

from app.repositories.app_settings import set_monthly_budget
from app.services.generation import planner
from app.services.generation.models import LeagueSeason, LeagueSeries, ProviderAttempt, stamp
from app.services.generation.planner import automatic_eligibility, history_auto, observe

from tests.test_generation_gateway import seed_job

OLD = {"event_at": 1, "week": 1, "season": 2026}


async def prepare(maker, budget):
    planner._history_memo.clear()
    await seed_job(maker)
    async with maker.begin() as db:
        (await db.get(LeagueSeries, "series")).activated_at = stamp() - 60
        await set_monthly_budget(db, budget)


async def reason(maker, feature):
    async with maker.begin() as db:
        return await automatic_eligibility(db, await db.get(LeagueSeason, "synthetic"), feature, OLD, stamp())


@pytest.mark.asyncio
async def test_old_stories_and_blurbs_are_automatic_while_a_monthly_limit_is_set(maker):
    await prepare(maker, 50.0)
    assert [await reason(maker, f) for f in ("trade_story", "gm_rating_blurb", "franchise_blurb")] == ["", "", ""]


@pytest.mark.asyncio
async def test_without_a_monthly_limit_old_content_waits(maker):
    await prepare(maker, 0.0)
    assert await reason(maker, "trade_story") == "monthly_limit_reserved"


@pytest.mark.asyncio
async def test_history_stops_once_half_the_monthly_limit_is_committed(maker):
    # Mutation: compare against the whole limit and history can starve this month's content.
    await prepare(maker, 50.0)
    async with maker.begin() as db:
        db.add(ProviderAttempt(id="spent", operation_id="job", stage=1, state="received",
            usage_state="known", cost_microusd=26_000_000, request_json="{}", created_at=stamp(),
            generation=1, request_digest="d", model="claude-haiku-4-5", receipt_json="{}"))
    async with maker.begin() as db:
        assert not await history_auto(db, "trade_story")
    assert await reason(maker, "trade_story") == "monthly_limit_reserved"


@pytest.mark.asyncio
async def test_a_league_that_is_not_set_up_waits(maker):
    await prepare(maker, 50.0)
    async with maker.begin() as db:
        (await db.get(LeagueSeries, "series")).activated_at = 0
    assert await reason(maker, "trade_story") == "league_not_ready"


@pytest.mark.asyncio
async def test_an_old_story_is_observed_ready_to_write(maker):
    await prepare(maker, 50.0)
    async with maker.begin() as db:
        row = await observe(db, series_id="series", league_id="synthetic", feature="trade_story",
            subject="old-trade", event="2020:trade:1", payload={"event_at": 5})
        assert (row.hold, row.eligible_at > 0) == ("", True)
        row = await observe(db, series_id="series", league_id="synthetic", feature="analyst",
            subject="old-recap", event="2020:week:01", payload={"event_at": 5, "week": 1})
        assert row.hold == "past_season"  # a season that ended
        current = await db.scalar(select(func.max(LeagueSeason.season)))
        row = await observe(db, series_id="series", league_id="synthetic", feature="analyst",
            subject="this-season", event=f"{current}:week:01",
            payload={"event_at": 5, "week": 1, "season": current})
        assert row.hold == ""  # an earlier week of the season being played
