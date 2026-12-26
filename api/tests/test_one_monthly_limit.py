"""What replaced the approvals: one limit, one switch, and videos off."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.config import get_settings
from app.db.base import Base
from app.db.models import AppSetting
from app.services.generation.models import (
    GenerationAudit,
    GenerationCandidate,
    GenerationOperation,
    LeagueSeason,
    ProviderAttempt,
    stamp,
)
from app.services.generation import planner
from app.services.generation.gateway import Gateway
from app.services.generation.provider_control import active_attempts
from app.services.generation.recap_models import (
    RecapEpisode,
    RecapProviderAttempt,
    RecapStage,
)
from app.services.generation.store import Held
from app.services.generation.worker import automatic_candidates
from sqlalchemy import create_engine, select

from tests.test_generation_gateway import REQUEST, FakeTransport
from tests.test_generation_history_auto import prepare
from tests.test_generation_postgres import pgmaker  # noqa: F401


def load_migration():
    path = Path(__file__).parents[1] / "migrations/versions/0026_one_monthly_limit.py"
    spec = importlib.util.spec_from_file_location("one_monthly_limit", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


@pytest.mark.parametrize("before", [None, "10.0", "0"])
def test_the_saved_monthly_limit_becomes_fifty_and_is_audited(before):
    migration = load_migration()
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        if before is not None:
            conn.execute(AppSetting.__table__.insert().values(key="llm_monthly_budget_usd", value=before))
        conn.execute(AppSetting.__table__.insert().values(key="something_else", value="kept"))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        saved = {row["key"]: row["value"] for row in conn.execute(select(AppSetting.__table__)).mappings()}
        assert saved == {"llm_monthly_budget_usd": "50.0", "something_else": "kept"}
        audit = conn.execute(select(GenerationAudit.__table__)).mappings().one()
        assert json.loads(audit["before_json"]) == {"value": before}


@pytest.mark.asyncio
async def test_the_server_can_switch_videos_off(maker, monkeypatch):
    # Mutation: hand a machine out, or prepare video work, while videos are off.
    from app.routes import media_worker
    from app.services.recap_video import workflow

    async def forbidden(*args, **kwargs):
        raise AssertionError("video work was looked for while videos are off")
    async def settled(*args):
        return None
    async def body(*args):
        return None
    monkeypatch.delenv("TRADE_GRADER_VIDEOS_ENABLED", raising=False)
    assert get_settings().videos_enabled is True  # owner decision 2026-12-26
    monkeypatch.setenv("TRADE_GRADER_VIDEOS_ENABLED", "false")
    assert get_settings().videos_enabled is False
    monkeypatch.setattr(media_worker, "get_sessionmaker", forbidden)
    monkeypatch.setattr(media_worker, "parse", body)
    monkeypatch.setattr(workflow, "reconcile_media_receipts", settled)
    monkeypatch.setattr("app.services.recap_video.video_scope.apply", forbidden)
    worker = SimpleNamespace(worker_id="w", capabilities=["render"])
    assert await media_worker.demand(worker) == {"needed": False}
    assert await media_worker.claim(None, worker) is None
    await workflow.advance_media(maker)


def check_old_corrections(conn):
    """Shared with the PostgreSQL run, where production's old rows live."""
    for key, event in (("old", "source-correction:abc"), ("week", "2026:week:16")):
        conn.execute(GenerationCandidate.__table__.insert().values(key=key, series_id="s", league_id="l",
            feature="analyst", subject=key, event=event, payload_json="{}", digest="d", revision=1,
            observed_at=1, eligible_at=1, hold=""))
        for state in ("held", "needs_attention", "succeeded"):
            conn.execute(GenerationOperation.__table__.insert().values(id=f"{key}-{state}", kind="generation",
                league_id="l", candidate_key=key, state=state, reason="old", active_key=f"{key}-{state}"))
    with Operations.context(MigrationContext.configure(conn)):
        load_migration().upgrade()
    rows = {r["key"]: (r["hold"], r["eligible_at"]) for r in conn.execute(
        select(GenerationCandidate.__table__)).mappings()}
    assert rows == {"old": ("old_correction_closed", 0), "week": ("", 1)}
    jobs = {r["id"]: (r["state"], r["active_key"]) for r in conn.execute(
        select(GenerationOperation.__table__)).mappings()}
    assert jobs["old-held"] == jobs["old-needs_attention"] == ("cancelled", None)
    assert jobs["old-succeeded"][0] == "succeeded" and jobs["week-held"] == ("held", "week-held")


def test_rewrites_prepared_by_the_old_rules_are_closed_at_the_upgrade():
    # Mutation: leave them open and each one buys a rewrite from outdated scores.
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        check_old_corrections(conn)


@pytest.mark.asyncio
async def test_rewrites_prepared_by_the_old_rules_are_closed_on_postgres(pgmaker):
    async with pgmaker.begin() as db:
        await (await db.connection()).run_sync(check_old_corrections)


@pytest.fixture
def ready(monkeypatch):
    async def ok(*args, **kwargs):
        return None
    monkeypatch.setattr("app.services.recap_video.readiness.require_readiness", ok)


async def spend(db, microusd):
    planner._history_memo.clear()
    db.add(ProviderAttempt(id="spent", operation_id="gone", stage=1, state="received", usage_state="known",
        cost_microusd=microusd, request_json="{}", created_at=stamp(), generation=1, request_digest="d",
        model="claude-haiku-4-5", receipt_json="{}"))
    await db.flush()


async def recap(db, week):
    return await planner.observe(db, series_id="series", league_id="synthetic", feature="analyst",
        subject=f"week-{week}", event=f"2026:week:{week:02d}", payload={"season": 2026, "week": week})


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["owner_cancelled", "recap_source_superseded", "old_correction_closed"])
async def test_a_week_whose_old_attempt_was_closed_is_still_written(maker, ready, why):
    # Mutation: count only self-repair's own closures and these weeks never get a recap.
    await prepare(maker, 50.0)
    async with maker.begin() as db:
        row = await recap(db, 3)
        first = (await automatic_candidates(db))[0][1]
        db.add(GenerationOperation(id="closed", kind="generation", feature="analyst", league_id="synthetic",
            series_id="series", subject=row.subject, state="cancelled", reason=why, authorization_key=first))
        await db.flush()
        assert [key for _, key in await automatic_candidates(db)] == [first + ":rewrite1"]


@pytest.mark.asyncio
async def test_playoff_recaps_are_new_content(maker, ready):
    # Mutation: compare with the last regular week and this week's recap waits.
    await prepare(maker, 50.0)
    async with maker.begin() as db:
        (await db.get(LeagueSeason, "synthetic")).latest_week = 14
        db.add(RecapEpisode(episode_id="e", series_id="series", season=2026, period_id="15",
            league_id="synthetic", week=15, nfl_weeks_json="[15]", admitted_at=1))
        await spend(db, 46_000_000)  # past every older share, on any day of the month
        assert [(await recap(db, week)).hold for week in (13, 14, 15, 16)] == [
            "monthly_limit_reserved", "monthly_limit_reserved", "", ""]


@pytest.mark.asyncio
@pytest.mark.parametrize("spent,holds", [(1_000_000, ["", ""]), (46_000_000, ["monthly_limit_reserved", ""])])
async def test_older_videos_use_only_the_older_share(maker, monkeypatch, spent, holds):
    # Mutation: let a season of videos spend what this week's recaps need.
    async def whole(*args):
        return True
    monkeypatch.setattr("app.services.recap_video.video_scope.whole_season", whole)
    await prepare(maker, 50.0)
    async with maker.begin() as db:
        season = await db.get(LeagueSeason, "synthetic")
        season.latest_week = 4
        await spend(db, spent)
        series = await db.get(planner.LeagueSeries, "series")
        assert [await planner.waiting_reason(db, series, season, "recap_video", {"season": 2026, "week": week})
                for week in (3, 4)] == holds


@pytest.mark.asyncio
async def test_queued_older_work_stops_at_its_share_of_the_limit(maker, monkeypatch):
    # Mutation: check the share only when work is queued and a backlog spends it all.
    monkeypatch.setenv("TRADE_GRADER_ADMIN_EMAILS", "owner@test.local")
    await prepare(maker, 50.0)
    async with maker.begin() as db:
        job = await db.get(GenerationOperation, "job")
        job.actor_kind, job.payload_json = "scheduler", json.dumps({"event_at": 1, "week": 1, "season": 2026})
        await spend(db, 46_000_000)
    transport = FakeTransport()
    with pytest.raises(Held, match="monthly_limit_reserved"):
        await Gateway(maker, transport, epoch="test-epoch").invoke("job", 1, 1, REQUEST)
    assert transport.sends == 0


@pytest.mark.asyncio
async def test_a_video_request_running_at_the_switch_off_is_ended(maker, monkeypatch):
    # Mutation: return early and it counts as running for its league forever.
    from app.services.recap_video import workflow
    monkeypatch.setenv("TRADE_GRADER_VIDEOS_ENABLED", "false")
    await prepare(maker, 50.0)
    async with maker.begin() as db:
        db.add(RecapStage(id="stage", episode_id="e", revision=1, kind="narrate", script_id="s", operation_id="o",
            input_json="{}", input_digest="d", policy_digest="p", state="running", lease_until=1))
        db.add(RecapProviderAttempt(id="call", stage_id="stage", episode_id="e", series_id="series",
            operation_id="o", provider="elevenlabs", account_key="primary", worker_id="w", generation=1, epoch="e",
            request_digest="d", request_json="{}", pricing_json="{}", authority_digest="a"))
    await workflow.advance_media(maker)
    async with maker() as db:
        assert (await db.get(RecapProviderAttempt, "call")).state == "unknown"
        assert await active_attempts(db, series_id="series") == 0
