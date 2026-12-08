"""The app remembers why work fails and whether repairing it helped."""
import asyncio

import pytest
from sqlalchemy import select

from app.services.generation import failure_ledger
from app.services.generation.commands import finish
from app.services.generation.failure_ledger import HOPELESS_AFTER, normalize, record
from app.services.generation.models import GenerationFailure, GenerationOperation, stamp
from app.services.generation.store import Held

from tests.test_generation_admin import admin_db as ledger_db  # noqa: F401
from tests.test_generation_self_repair import LATER, add, job, run_sweep


def failures(maker):
    async def run():
        async with maker() as db:
            return list((await db.scalars(select(GenerationFailure))).all())
    return asyncio.run(run())


def fail(maker, ident, code, error):
    async def run():
        async with maker.begin() as db:
            return (await record(db, await db.get(GenerationOperation, ident), code, error)).fingerprint
    return asyncio.run(run())


def test_the_same_bug_reads_the_same_whatever_ids_and_numbers_it_carries():
    one = normalize("Week 13 of league 1314349348707921920 failed: https://x.test/a?b=1 job 3d80f20b-3f7d-4a0e-9fe3-1403705a23a3")
    two = normalize("Week 7 of league 1312084216237793280 failed: https://y.test/z job a0c952bb-2772-4148-890d-bad7d36269de")
    assert one == two == "Week # of league # failed: # job #"


def test_repeats_of_one_failure_share_a_row_and_different_failures_do_not(ledger_db):  # noqa: F811
    add(ledger_db, "a", "running", "")
    add(ledger_db, "b", "running", "")
    first = fail(ledger_db, "a", "execution_failed", KeyError("week 12"))
    assert fail(ledger_db, "b", "execution_failed", KeyError("week 13")) == first
    assert fail(ledger_db, "b", "execution_failed", ValueError("week 13")) != first
    # A named stop carries its meaning in the code, never in exception text.
    fail(ledger_db, "a", "feature_paused", Held("feature_paused"))
    rows = {(r.code, r.error_class): r.count for r in failures(ledger_db)}
    assert rows == {("execution_failed", "KeyError"): 2, ("execution_failed", "ValueError"): 1,
                    ("feature_paused", ""): 1}
    assert job(ledger_db, "b").failure_fingerprint != first


def test_a_repair_that_ends_in_finished_work_is_remembered_as_working(ledger_db):  # noqa: F811
    add(ledger_db, "paused", "held", "worker_shutdown")
    run_sweep(ledger_db)
    (row,) = failures(ledger_db)
    assert (row.code, row.repairs_tried, row.repairs_worked) == ("worker_shutdown", 1, 0)
    async def complete():
        async with ledger_db.begin() as db:
            saved = await db.get(GenerationOperation, "paused")
            saved.state, saved.lease_until = "running", stamp() + 600
            await db.flush()
            await finish(db, "paused", saved.generation)
    asyncio.run(complete())
    (row,) = failures(ledger_db)
    assert (row.repairs_tried, row.repairs_worked) == (1, 1)
    assert job(ledger_db, "paused").failure_fingerprint == ""


def test_a_failure_repairs_never_fix_goes_straight_to_the_owner(ledger_db):  # noqa: F811
    # Mutation: keep spending attempts on a bug that has failed every repair so far.
    add(ledger_db, "first", "held", "worker_shutdown")
    run_sweep(ledger_db)
    async def teach():
        async with ledger_db.begin() as db:
            row = (await db.scalars(select(GenerationFailure))).one()
            row.repairs_tried, row.repairs_worked = HOPELESS_AFTER, 0
    asyncio.run(teach())
    add(ledger_db, "fresh", "held", "worker_shutdown")
    result = run_sweep(ledger_db)
    assert job(ledger_db, "fresh").state == "held" and job(ledger_db, "fresh").retry_count == 0
    assert result["owner"] >= 1
    assert result["problems"][0]["code"] == "worker_shutdown"


def test_a_failure_repairs_reliably_fix_is_retried_sooner(ledger_db):  # noqa: F811
    add(ledger_db, "first", "held", "worker_shutdown")
    assert run_sweep(ledger_db, later=120)["waiting"] == 1
    run_sweep(ledger_db)
    async def teach():
        async with ledger_db.begin() as db:
            row = (await db.scalars(select(GenerationFailure))).one()
            row.repairs_tried, row.repairs_worked = 5, 5
    asyncio.run(teach())
    add(ledger_db, "fresh", "held", "worker_shutdown")
    assert run_sweep(ledger_db, later=120)["repaired"] == 1
    assert run_sweep(ledger_db)["problems"] == []


def test_free_imports_are_never_judged_hopeless(ledger_db):  # noqa: F811
    add(ledger_db, "import", "held", "worker_shutdown", kind="refresh", feature="", subject="",
        max_calls=0)
    async def teach():
        async with ledger_db.begin() as db:
            saved = await db.get(GenerationOperation, "import")
            row = await failure_ledger.for_job(db, saved)
            row.repairs_tried = 50
    asyncio.run(teach())
    assert run_sweep(ledger_db, later=LATER)["repaired"] == 1


@pytest.mark.asyncio
async def test_learning_never_changes_what_a_job_may_spend(ledger_db):  # noqa: F811
    async with ledger_db.begin() as db:
        db.add(GenerationOperation(id="paid", kind="generation", league_id="synthetic", series_id="series",
            feature="gm_rating_blurb", subject="paid", state="held", reason="worker_shutdown",
            max_calls=2, calls=1, generation=1, actor_id="owner"))
    async with ledger_db.begin() as db:
        from app.services.generation.self_repair import sweep
        await sweep(db, stamp() + LATER)
        saved = await db.get(GenerationOperation, "paid")
        assert (saved.max_calls, saved.calls) == (2, 1)


@pytest.mark.asyncio
async def test_the_worker_records_a_real_failure_with_its_cause(maker, tmp_path):
    # Mutation: stop recording in the worker, leaving only "execution_failed" in the logs.
    import json

    from app.services.generation.worker import Worker
    from tests.test_generation_gateway import BODY, FakeTransport
    from tests.test_generation_worker import prepare
    await prepare(maker)
    body = {**BODY, "content": [{"type": "text", "text": json.dumps({"blurb": "Strong record.",
        "highlights": {"invented_pillar": "Unsupported claim"}})}]}
    await Worker(maker, tmp_path, transport=FakeTransport(body=json.dumps(body)), epoch="test-epoch").tick()
    async with maker() as db:
        (row,) = (await db.scalars(select(GenerationFailure))).all()
        saved = await db.get(GenerationOperation, "job")
        assert (row.feature, row.code, row.error_class, row.count) == ("gm_rating_blurb", "execution_failed", "ValueError", 1)
        assert row.sample.startswith("Content validation failed")
        assert saved.failure_fingerprint == row.fingerprint and saved.state == "needs_attention"


def test_a_job_that_only_stopped_at_a_safety_stop_is_never_judged_hopeless(ledger_db):  # noqa: F811
    # Production 2026-12-08: thirteen stories were resumed while their stop was
    # shut, each resume counted as a failed repair, and once the stop reopened
    # they were left for the owner as a bug with no button to free them.
    add(ledger_db, "gated", "held", "feature_breaker_open")
    async def teach():
        async with ledger_db.begin() as db:
            row = await failure_ledger.for_job(db, await db.get(GenerationOperation, "gated"))
            row.repairs_tried, row.repairs_worked = HOPELESS_AFTER + 3, 0
    asyncio.run(teach())
    assert run_sweep(ledger_db)["repaired"] == 1
    assert job(ledger_db, "gated").state == "queued"


def test_a_job_waiting_on_its_yahoo_proof_of_access_is_never_judged_hopeless(ledger_db):  # noqa: F811
    # Production 2026-12-08: two blurbs were resumed six times before the job
    # learned to renew its own proof, and were then left for the owner although
    # the owner's Yahoo sign-in was connected the whole time.
    add(ledger_db, "proof", "held", "provider_grant_changed")
    async def teach():
        async with ledger_db.begin() as db:
            row = await failure_ledger.for_job(db, await db.get(GenerationOperation, "proof"))
            row.repairs_tried, row.repairs_worked = HOPELESS_AFTER + 3, 0
    asyncio.run(teach())
    assert run_sweep(ledger_db)["repaired"] == 1
    assert job(ledger_db, "proof").state == "queued"

