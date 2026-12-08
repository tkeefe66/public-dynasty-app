"""Stopped work repairs itself; the owner is asked only when nothing is left to try."""
import asyncio
import json

from sqlalchemy import select

from app.services.generation import self_repair
from app.services.generation.commands import attention
from app.services.generation.models import (
    GenerationAudit,
    GenerationControl,
    GenerationOperation,
    ProviderAttempt,
    stamp,
)
from app.services.generation.self_repair import MAX_PAID_ATTEMPTS, PROBE_DELAYS, sweep

from tests.test_generation_admin import admin_db as repair_db  # noqa: F401

LATER = 10 ** 6  # far past every backoff


def add(maker, ident, state, reason, **extra):
    async def run():
        async with maker.begin() as db:
            db.add(GenerationOperation(**{"id": ident, "kind": "generation", "league_id": "synthetic",
                "series_id": "series", "feature": "gm_rating_blurb", "subject": ident, "state": state,
                "reason": reason, "max_calls": 2, "generation": 1, "actor_id": "owner", **extra}))
    asyncio.run(run())


def run_sweep(maker, later=LATER):
    async def run():
        async with maker.begin() as db:
            return await sweep(db, stamp() + later)
    return asyncio.run(run())


def job(maker, ident):
    async def run():
        async with maker() as db:
            return await db.get(GenerationOperation, ident)
    return asyncio.run(run())


def set_breaker(maker, value):
    async def run():
        async with maker.begin() as db:
            (await db.get(GenerationControl, "global")).breakers_json = json.dumps(value)
    asyncio.run(run())


def breaker(maker):
    async def run():
        async with maker() as db:
            return json.loads((await db.get(GenerationControl, "global")).breakers_json)
    return asyncio.run(run()).get("gm_rating_blurb", {})


def test_a_paused_job_continues_by_itself_within_its_original_allowance(repair_db):  # noqa: F811
    # A deploy pauses whatever was running; nobody should have to press Continue.
    add(repair_db, "paused", "held", "worker_shutdown")
    result = run_sweep(repair_db)
    row = job(repair_db, "paused")
    assert (row.state, row.max_calls, row.retry_count) == ("queued", 2, 1)
    assert result["repaired"] == 1 and result["owner"] == 0


def test_a_job_parked_behind_a_safety_stop_continues_once_the_stop_is_cleared(repair_db):  # noqa: F811
    # The Continue button never offered these: they waited forever after a restart.
    add(repair_db, "behind", "held", "feature_breaker_open")
    set_breaker(repair_db, {"gm_rating_blurb": {"open": True, "failures": 3, "opened_at": stamp() + LATER, "probes": 3}})
    assert run_sweep(repair_db)["waiting"] == 1
    assert job(repair_db, "behind").state == "held"
    set_breaker(repair_db, {"gm_rating_blurb": {"open": False, "failures": 0}})
    assert run_sweep(repair_db)["repaired"] == 1
    assert job(repair_db, "behind").state == "queued"


def test_a_job_waits_out_its_backoff_before_another_attempt(repair_db):  # noqa: F811
    add(repair_db, "recent", "held", "worker_shutdown")
    assert run_sweep(repair_db, later=10)["waiting"] == 1
    assert job(repair_db, "recent").state == "held"


def test_paid_attempts_are_bounded_and_then_the_owner_is_asked(repair_db):  # noqa: F811
    add(repair_db, "stuck", "held", "worker_shutdown", retry_count=MAX_PAID_ATTEMPTS)
    result = run_sweep(repair_db)
    assert job(repair_db, "stuck").state == "held"
    assert result == {**result, "repaired": 0, "owner": 1}


def test_a_failed_paid_job_is_never_given_a_new_allowance(repair_db):  # noqa: F811
    # Mutation: resume needs_attention work, which would buy a replacement unasked.
    add(repair_db, "failed", "needs_attention", "execution_failed", calls=2)
    add(repair_db, "restored", "held", "restore_reapproval_required")
    result = run_sweep(repair_db)
    assert job(repair_db, "failed").state == "needs_attention"
    assert job(repair_db, "restored").state == "held"
    assert result["repaired"] == 0 and result["owner"] >= 2


def test_an_unknown_provider_outcome_is_never_resent(repair_db):  # noqa: F811
    add(repair_db, "unknown", "held", "worker_shutdown", calls=1)
    async def attempt():
        async with repair_db.begin() as db:
            db.add(ProviderAttempt(operation_id="unknown", stage=1, generation=1, request_digest="d",
                request_json="{}", model="m", state="unknown"))
    asyncio.run(attempt())
    run_sweep(repair_db)
    assert job(repair_db, "unknown").state == "held"


def test_resumes_trickle_so_one_bad_feature_cannot_burn_every_job(repair_db):  # noqa: F811
    for index in range(5):
        add(repair_db, f"many-{index}", "held", "worker_shutdown", created_at=100 + index)
    assert run_sweep(repair_db)["repaired"] == self_repair.PAID_RESUMES_PER_FEATURE


def test_a_free_import_paused_by_a_deploy_resumes(repair_db):  # noqa: F811
    add(repair_db, "import", "held", "worker_shutdown", kind="refresh", feature="", subject="",
        max_calls=0)
    result = run_sweep(repair_db)
    row = job(repair_db, "import")
    assert (row.state, result["repaired"], result["owner"]) == ("queued", 1, 0)


def test_a_safety_stop_tests_itself_then_stays_closed_after_the_last_test(repair_db):  # noqa: F811
    now = stamp()
    set_breaker(repair_db, {"gm_rating_blurb": {"open": True, "failures": 3}})
    # First sight of an old stop only starts its clock.
    run_sweep(repair_db, later=0)
    assert breaker(repair_db)["open"] is True and "opened_at" in breaker(repair_db)
    assert run_sweep(repair_db, later=PROBE_DELAYS[0] - 60)["probed"] == []
    result = run_sweep(repair_db, later=PROBE_DELAYS[0] + 60)
    state = breaker(repair_db)
    assert result["probed"] == ["gm_rating_blurb"]
    assert (state["open"], state["probes"], state["probing"]) == (False, 1, True)
    # One failure away from closing again.
    async def fail():
        async with repair_db.begin() as db:
            row = GenerationOperation(id="probe", kind="generation", league_id="synthetic", series_id="series",
                feature="gm_rating_blurb", subject="probe", state="running", max_calls=2, generation=1,
                lease_until=stamp() + 600)
            db.add(row)
            await db.flush()
            await attention(db, "probe", 1, "execution_failed")
            assert await db.scalar(select(GenerationAudit.id).where(GenerationAudit.action == "breaker_probe"))
    asyncio.run(fail())
    state = breaker(repair_db)
    assert state["open"] is True and state["probes"] == 1 and "probing" not in state
    set_breaker(repair_db, {"gm_rating_blurb": {"open": True, "failures": 3, "opened_at": now,
                                                "probes": len(PROBE_DELAYS)}})
    assert run_sweep(repair_db)["probed"] == []
    assert breaker(repair_db)["open"] is True


def test_only_one_job_tests_a_safety_stop(repair_db):  # noqa: F811
    for index in range(3):
        add(repair_db, f"probe-{index}", "held", "feature_breaker_open", created_at=100 + index)
    set_breaker(repair_db, {"gm_rating_blurb": {"open": True, "failures": 3, "opened_at": stamp()}})
    assert run_sweep(repair_db, later=PROBE_DELAYS[0] + 60)["repaired"] == 1
    # The test job is still queued, so the next sweep lets nothing else through.
    assert run_sweep(repair_db, later=PROBE_DELAYS[0] + 400)["repaired"] == 0


def test_overview_reports_what_is_left_for_the_owner(client, repair_db):  # noqa: F811
    add(repair_db, "paused", "held", "worker_shutdown")
    add(repair_db, "failed", "needs_attention", "execution_failed", calls=2)
    run_sweep(repair_db)
    status = client.get("/api/admin/generation").json()["self_repair"]
    assert status["repaired"] == 1 and status["owner"] >= 1


def test_a_job_whose_league_connection_is_gone_is_not_retried(repair_db):  # noqa: F811
    # Production, first sweep: six Yahoo jobs resumed and stopped again within seconds.
    add(repair_db, "orphan", "held", "provider_grant_changed", actor_id="someone-removed")
    result = run_sweep(repair_db)
    row = job(repair_db, "orphan")
    assert (row.state, row.retry_count) == ("held", 0) and result["owner"] >= 1


YAHOO = "470.l.1"


def yahoo(maker, *, status="connected", generation="new", grant="new"):
    from app.db.models import LeagueMembership, YahooConnection, YahooLeagueGrant

    async def run():
        async with maker.begin() as db:
            db.add(LeagueMembership(user_id="owner", league_id=YAHOO, league_name="Synthetic Yahoo"))
            db.add(YahooConnection(user_id="owner", generation=generation, sealed_tokens="x",
                                   expires_at=0, status=status))
            if grant:
                # Expired on purpose: the five-minute proof is renewed when the job runs.
                db.add(YahooLeagueGrant(user_id="owner", league_id=YAHOO, generation=grant, expires_at=1))
    asyncio.run(run())


def test_backlog_continues_after_the_same_member_reconnects_yahoo(repair_db):  # noqa: F811
    # Mutation: leave the saved sign-in id alone and the job fails the same way forever.
    yahoo(repair_db)
    add(repair_db, "backlog", "held", "provider_grant_changed", league_id=YAHOO,
        connection_generation="old", actor_kind="admin")
    result = run_sweep(repair_db)
    row = job(repair_db, "backlog")
    assert (row.state, row.connection_generation, row.max_calls) == ("queued", "new", 2)
    assert result["repaired"] == 1 and result["reconnect"] == 0

    async def audits():
        async with repair_db() as db:
            return (await db.scalars(select(GenerationAudit.action).where(
                GenerationAudit.target == "backlog"))).all()
    assert "job_connection_rebound" in asyncio.run(audits())


def test_a_refused_yahoo_sign_in_waits_for_the_member_and_is_listed(client, repair_db):  # noqa: F811
    yahoo(repair_db, status="reconnect", generation="old", grant="old")
    add(repair_db, "stuck", "held", "provider_grant_changed", league_id=YAHOO, connection_generation="old")
    result = run_sweep(repair_db)
    assert (job(repair_db, "stuck").state, result["reconnect"], result["repaired"]) == ("held", 1, 0)
    listed = client.get("/api/admin/generation").json()["reconnect"]
    assert [(row["league_id"], row["name"], row["waiting_jobs"]) for row in listed] == [(YAHOO, "Synthetic Yahoo", 1)]
    assert "refused" in listed[0]["members"][0]["reason"]


def test_a_connected_league_is_not_listed(client, repair_db):  # noqa: F811
    yahoo(repair_db)
    assert client.get("/api/admin/generation").json()["reconnect"] == []


def test_a_free_import_stuck_on_a_lost_sign_in_is_closed_so_the_next_one_can_start(repair_db):  # noqa: F811
    # A stopped import is "active", so every later scheduled import joined it forever.
    yahoo(repair_db, grant="")
    add(repair_db, "import", "held", "provider_grant_changed", kind="refresh", feature="",
        league_id=YAHOO, max_calls=0, connection_generation="old")
    result = run_sweep(repair_db)
    assert (job(repair_db, "import").state, result["cleared"]) == ("cancelled", 1)


def test_a_job_left_for_the_owner_logs_its_reason_once(repair_db, caplog):  # noqa: F811
    # The alert email groups jobs; this line is how a review reads each one.
    from app.services.generation import self_repair
    self_repair._reported.clear()
    add(repair_db, "stuck", "held", "worker_shutdown", retry_count=MAX_PAID_ATTEMPTS)
    with caplog.at_level("INFO", logger=self_repair.log.name):
        run_sweep(repair_db)
        run_sweep(repair_db)
    lines = [r.getMessage() for r in caplog.records if "self-repair owner" in r.getMessage()]
    assert len(lines) == 1
    assert "operation=stuck" in lines[0] and "was=held/worker_shutdown" in lines[0]
