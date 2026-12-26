"""Stopped work repairs itself. Nothing waits for an approval."""
import asyncio
import json

import pytest
from sqlalchemy import select

from app.services.generation import self_repair
from app.services.generation.commands import OWNER_RETRY, REWRITE
from app.services.generation.models import (
    ArtifactHead,
    ContentArtifact,
    GenerationAudit,
    GenerationCandidate,
    GenerationControl,
    GenerationOperation,
    GenerationOutbox,
    ProviderAttempt,
    stamp,
)
from app.services.generation.self_repair import DAILY_WRITES, MAX_RESUMES, MAX_WRITES, sweep

from tests.test_generation_admin import admin_db as repair_db  # noqa: F401

LATER = 10 ** 6  # far past every backoff


@pytest.fixture(autouse=True)
def fresh_status():
    self_repair.STATUS.clear()
    yield
    self_repair.STATUS.clear()


def write(maker, *rows):
    async def run():
        async with maker.begin() as db:
            db.add_all(rows)
    asyncio.run(run())


def add(maker, ident, state, reason, **extra):
    write(maker, GenerationOperation(**{"id": ident, "kind": "generation", "league_id": "synthetic",
        "series_id": "series", "feature": "gm_rating_blurb", "subject": ident, "state": state,
        "reason": reason, "max_calls": 2, "generation": 1, "actor_id": "owner", **extra}))


def attempt(maker, ident, stage=1, **extra):
    write(maker, ProviderAttempt(**{"operation_id": ident, "stage": stage, "generation": 1,
        "request_digest": "d", "request_json": "{}", "model": "m", "state": "received",
        "usage_state": "known", "cost_microusd": 1000, **extra}))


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


def load(maker, model, ident):
    async def run():
        async with maker() as db:
            return await db.get(model, ident)
    return asyncio.run(run())


def test_interrupted_writing_continues_within_its_original_allowance(repair_db):  # noqa: F811
    # Mutation: hand the resumed job a fresh allowance.
    add(repair_db, "paused", "held", "worker_shutdown", calls=1)
    attempt(repair_db, "paused")
    assert run_sweep(repair_db)["repaired"] == 1
    row = job(repair_db, "paused")
    assert (row.state, row.reason, row.calls, row.max_calls) == ("queued", "", 1, 2)


def test_a_job_waits_out_its_backoff_before_another_attempt(repair_db):  # noqa: F811
    add(repair_db, "recent", "held", "worker_shutdown")
    assert run_sweep(repair_db, later=0)["waiting"] == 1
    assert job(repair_db, "recent").state == "held"


@pytest.mark.parametrize("reason", ["worker_shutdown", "capability_unknown", "attempt_allowance_exhausted",
    "request_model_changed", "pricing_unknown", "checkpoint_request_changed", "some_stop_nobody_foresaw"])
def test_writing_that_cannot_continue_is_closed_and_written_again(repair_db, reason):  # noqa: F811
    # Mutation: leave any one of these for a person, which is what the approvals did.
    add(repair_db, "stuck", "needs_attention", reason, calls=2, retry_count=MAX_RESUMES)
    assert run_sweep(repair_db)["cleared"] == 1
    row = job(repair_db, "stuck")
    assert (row.state, row.reason) == ("cancelled", REWRITE)


@pytest.mark.parametrize("before,wait", [(MAX_WRITES - 1, 86400), (MAX_WRITES + DAILY_WRITES - 1, 7 * 86400)])
def test_a_failed_fact_check_slows_down_and_never_stops_for_the_owner(repair_db, before, wait):  # noqa: F811
    # Mutation: drop the wait and one unwritable story is bought on every sweep,
    # or stop for good and it waits for a person who was told nothing needs them.
    for n in range(before):
        add(repair_db, f"try{n}", "cancelled", REWRITE, subject="story", calls=2)
    add(repair_db, "last", "needs_attention", "execution_failed", subject="story", calls=2)
    result = run_sweep(repair_db, later=wait - 60)
    assert (result["retrying"], result["failed"], result["cleared"]) == (1, 0, 0)
    assert result["needs_owner"] == {} and self_repair.STATUS["slow"] == ["last"]
    assert run_sweep(repair_db, later=wait + 60)["cleared"] == 1
    assert (job(repair_db, "last").state, job(repair_db, "last").reason) == ("cancelled", REWRITE)


def test_restored_work_is_the_one_thing_left_to_the_owner(repair_db):  # noqa: F811
    # Mutation: rewrite it and something already paid for is bought twice.
    add(repair_db, "restored", "held", "restore_reapproval_required")
    result = run_sweep(repair_db)
    assert result["failed"] == 1 and list(result["needs_owner"]) == ["job:restored"]


def test_try_again_earns_a_full_new_round_of_writes(repair_db):  # noqa: F811
    # Mutation: count writes from before the owner's button and it does nothing.
    for n in range(MAX_WRITES - 1):
        add(repair_db, f"try{n}", "cancelled", REWRITE, subject="story", calls=2, created_at=100, updated_at=100)
    add(repair_db, "asked", "cancelled", OWNER_RETRY, subject="story", calls=2, created_at=100, updated_at=200)
    add(repair_db, "again", "needs_attention", "execution_failed", subject="story", calls=2, created_at=300)
    assert run_sweep(repair_db)["cleared"] == 1


def test_a_failed_blurb_from_last_week_does_not_block_this_week(repair_db):  # noqa: F811
    # Mutation: report it as failed, which keeps the subject busy for good.
    week = lambda n: json.dumps({"season": 2026, "week": n})  # noqa: E731
    write(repair_db, GenerationCandidate(key="blurb", series_id="series", league_id="synthetic",
        feature="gm_rating_blurb", subject="story", event="2026:week:06", payload_json=week(6), digest="d"))
    for n in range(MAX_WRITES - 1):
        add(repair_db, f"try{n}", "cancelled", REWRITE, subject="story", calls=2, candidate_key="blurb", payload_json=week(5))
    add(repair_db, "last", "needs_attention", "execution_failed", subject="story", calls=2,
        candidate_key="blurb", payload_json=week(5))
    assert run_sweep(repair_db)["cleared"] == 1


def test_an_unknown_provider_outcome_is_never_resent(repair_db):  # noqa: F811
    # The lost request keeps its own row; a new write is a new, separately priced job.
    add(repair_db, "lost", "held", "provider_outcome_unknown", calls=1)
    attempt(repair_db, "lost", state="unknown", usage_state="unknown", cost_microusd=None)
    assert run_sweep(repair_db)["repaired"] == 0
    assert job(repair_db, "lost").state == "cancelled"


def test_nothing_is_tried_while_writing_is_off(repair_db):  # noqa: F811
    async def off():
        async with repair_db.begin() as db:
            (await db.get(GenerationControl, "global")).hold = "owner_paused"
    asyncio.run(off())
    add(repair_db, "stuck", "needs_attention", "execution_failed", calls=2)
    result = run_sweep(repair_db)
    assert result["waiting"] == 1 and result["needs_owner"] == {}


def test_a_full_monthly_limit_continues_without_the_owner(repair_db):  # noqa: F811
    # Mutation: leave it for the owner, so every month's limit strands work for good.
    add(repair_db, "capped", "held", "monthly_limit_reached")
    assert run_sweep(repair_db, later=60)["waiting"] == 1
    result = run_sweep(repair_db)
    assert result["repaired"] == 1 and result["needs_owner"] == {}


def test_content_readers_already_have_is_closed_not_bought_again(repair_db):  # noqa: F811
    write(repair_db, ContentArtifact(id="published", series_id="series", league_id="synthetic", subject="done",
            feature="gm_rating_blurb", payload_json="{}", digest="d", provenance="generated", facts_json="{}"),
        ArtifactHead(subject="done", artifact_id="published", revision=1))
    add(repair_db, "done", "needs_attention", "execution_failed", calls=2, created_at=1)
    assert run_sweep(repair_db)["cleared"] == 1
    assert job(repair_db, "done").reason != REWRITE


def test_a_video_job_is_closed_while_videos_are_off(repair_db):  # noqa: F811
    add(repair_db, "video", "held", "media_preflight_required", feature="recap_video")
    result = run_sweep(repair_db)
    assert result["cleared"] == 1 and result["needs_owner"] == {}


def test_a_free_import_paused_by_a_deploy_is_replaced_by_a_fresh_one(repair_db):  # noqa: F811
    # A stopped import counts as active, so every later one joined it forever.
    add(repair_db, "import", "held", "worker_shutdown", kind="refresh", feature="", max_calls=0)
    assert run_sweep(repair_db)["cleared"] == 1
    assert job(repair_db, "import").state == "cancelled"


def published(maker, retries=0, head="saved"):
    write(maker, ContentArtifact(id="saved", series_id="series", league_id="synthetic", subject="week",
            feature="analyst", payload_json=json.dumps({"season": 2026, "week": 4}), digest="d",
            provenance="generated", facts_json="{}"),
        ArtifactHead(subject="week", artifact_id=head, revision=1),
        GenerationOutbox(id="out", key="artifact:saved", kind="artifact", payload_json="{}", error="projection_failed"),
        *[GenerationAudit(actor_id="self-repair", action="projection_retry", target="out", reason="r", created_at=1)
          for _ in range(retries)])


def test_finished_writing_that_missed_the_page_is_published_again_for_free(repair_db):  # noqa: F811
    published(repair_db)
    assert run_sweep(repair_db)["repaired"] == 1
    assert load(repair_db, GenerationOutbox, "out").error == ""


def test_an_older_version_never_replaces_a_newer_one(repair_db):  # noqa: F811
    published(repair_db, head="newer")
    assert run_sweep(repair_db)["cleared"] == 1
    assert load(repair_db, GenerationOutbox, "out").delivered


def test_a_page_that_cannot_be_saved_is_tried_daily_after_five_tries(repair_db):  # noqa: F811
    published(repair_db, retries=5)
    result = run_sweep(repair_db, later=-stamp() + 1000)
    assert result["retrying"] == 1 and result["needs_owner"] == {}


def test_a_job_whose_member_was_removed_is_not_hidden(repair_db):  # noqa: F811
    add(repair_db, "orphan", "needs_attention", "membership_removed", actor_id="someone-removed",
        retry_count=MAX_RESUMES)
    run_sweep(repair_db)
    assert job(repair_db, "orphan").state == "cancelled"  # the next one runs under a member who is here


YAHOO = "470.l.1"


def yahoo(maker, *, status="connected", generation="new", grant="new"):
    from app.db.models import LeagueMembership, YahooConnection, YahooLeagueGrant
    write(maker, LeagueMembership(user_id="owner", league_id=YAHOO, league_name="Synthetic Yahoo"),
        YahooConnection(user_id="owner", generation=generation, sealed_tokens="x", expires_at=0, status=status),
        # Expired on purpose: the five-minute proof is renewed when the job runs.
        *([YahooLeagueGrant(user_id="owner", league_id=YAHOO, generation=grant, expires_at=1)] if grant else []))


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
    assert [(row["league_id"], row["name"]) for row in listed] == [(YAHOO, "Synthetic Yahoo")]
    assert "refused" in listed[0]["members"][0]["reason"]


def test_a_connected_league_is_not_listed(client, repair_db):  # noqa: F811
    yahoo(repair_db)
    assert client.get("/api/admin/generation").json()["reconnect"] == []


def test_a_free_import_stuck_on_a_lost_sign_in_is_closed_so_the_next_one_can_start(repair_db):  # noqa: F811
    yahoo(repair_db, grant="")
    add(repair_db, "import", "held", "provider_grant_changed", kind="refresh", feature="",
        league_id=YAHOO, max_calls=0, connection_generation="old")
    result = run_sweep(repair_db)
    assert (job(repair_db, "import").state, result["cleared"]) == ("cancelled", 1)


def test_slowing_down_is_logged_once_and_an_unpriced_answer_is_described_without_content(repair_db, caplog):  # noqa: F811
    for n in range(MAX_WRITES - 1):
        add(repair_db, f"try{n}", "cancelled", REWRITE, subject="odd", calls=2)
    add(repair_db, "odd", "needs_attention", "pricing_unknown", calls=1)
    attempt(repair_db, "odd", cost_microusd=None, usage_json=json.dumps({"input_tokens": 9, "new_field": {"a": 1}}),
        receipt_json=json.dumps({"status": 200, "headers": {},
            "body": json.dumps({"model": "m-2", "content": [{"text": "private prose"}]})}))
    with caplog.at_level("INFO", logger=self_repair.log.name):
        run_sweep(repair_db, later=80000)
        run_sweep(repair_db, later=80000)
    lines = [r.getMessage() for r in caplog.records]
    assert len([line for line in lines if "slowed down" in line and "operation=odd" in line]) == 1
    line = next(line for line in lines if "unpriced request" in line)
    assert "answered_model=m-2" in line and "'input_tokens': 9" in line and "'new_field': ['a']" in line
    assert "private prose" not in line
