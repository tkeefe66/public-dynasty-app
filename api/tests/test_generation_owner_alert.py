"""One email when self-repair is out of options; silence otherwise."""
import asyncio
import json

from app.db.models import User
from app.repositories.app_settings import get_setting, set_monthly_budget
from app.services.generation import owner_alert, planner
from app.services.generation.models import stamp
from app.services.generation.owner_alert import MIN_GAP, maybe_send
from app.services.generation.commands import REWRITE
from app.services.generation.models import GenerationOperation
from app.services.generation.self_repair import MAX_PAID_ATTEMPTS

from tests.test_generation_admin import admin_db as alert_db  # noqa: F401
from tests.test_generation_self_repair import add, job, run_sweep

A = {"job:a": "Trade stories: stopped after every automatic retry"}
T = 10 ** 9
AB = {**A, "job:b": "Weekly Analyst: stopped after every automatic retry"}


def send(maker, current, now, sent, fail=False):
    async def transport(ident, payload):
        if fail:
            raise RuntimeError("provider down")
        sent.append((ident, payload))
        return "id"

    async def run():
        async with maker.begin() as db:
            if not await owner_alert._recipient(db):
                db.add(User(id="admin-user", google_sub="alert-admin", email="owner@example.com", name="Owner", is_admin=True))
        return await maybe_send(maker, current, now, transport)
    return asyncio.run(run())


def state(maker):
    async def run():
        async with maker() as db:
            return json.loads(await get_setting(db, owner_alert.KEY) or "{}")
    return asyncio.run(run())


def test_one_email_for_a_new_problem_and_none_while_it_just_sits_there(alert_db, monkeypatch):  # noqa: F811
    # Mutation: drop the `seen` set and the owner gets an email every five minutes.
    monkeypatch.setenv("TRADE_GRADER_ADMIN_EMAILS", "owner@example.com")
    sent = []
    assert send(alert_db, A, T, sent) is True
    assert send(alert_db, A, T + MIN_GAP * 3, sent) is False
    assert len(sent) == 1
    text = sent[0][1]["text"]
    assert "1 thing needs you" in text and "No new AI calls" in text
    assert sent[0][1]["to"] == ["owner@example.com"]


def test_a_second_problem_waits_for_the_gap_and_is_not_lost(alert_db, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TRADE_GRADER_ADMIN_EMAILS", "owner@example.com")
    sent = []
    send(alert_db, A, T, sent)
    assert send(alert_db, AB, T + MIN_GAP - 1, sent) is False
    assert send(alert_db, AB, T + MIN_GAP, sent) is True
    assert "2 things need you" in sent[1][1]["text"] and "1 new" in sent[1][1]["text"]


def test_a_problem_that_was_fixed_and_came_back_alerts_again(alert_db, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TRADE_GRADER_ADMIN_EMAILS", "owner@example.com")
    sent = []
    send(alert_db, A, T, sent)
    assert send(alert_db, {}, T + 1000, sent) is False
    assert state(alert_db)["seen"] == []
    assert send(alert_db, A, T + MIN_GAP, sent) is True


def test_a_failed_send_is_not_recorded_as_sent(alert_db, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TRADE_GRADER_ADMIN_EMAILS", "owner@example.com")
    sent = []
    try:
        send(alert_db, A, T, sent, fail=True)
    except RuntimeError:
        pass
    assert state(alert_db) == {}
    assert send(alert_db, A, T + 300, sent) is True


def test_without_email_settings_nothing_is_sent_or_recorded(alert_db, monkeypatch):  # noqa: F811
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    assert asyncio.run(maybe_send(alert_db, A, T)) is False
    assert state(alert_db) == {}


def test_the_sweep_lists_exhausted_jobs_for_the_alert(alert_db):  # noqa: F811
    add(alert_db, "spent", "held", "worker_shutdown", retry_count=MAX_PAID_ATTEMPTS)
    add(alert_db, "fresh", "held", "worker_shutdown")
    needs = run_sweep(alert_db)["needs_owner"]
    assert list(needs) == ["job:spent"]
    assert needs["job:spent"].startswith("Franchise Rating blurbs")


def test_old_content_that_used_up_its_attempts_on_the_dropped_approval_runs_again(alert_db):  # noqa: F811
    # Mutation: without the forgiveness these stay with the owner forever,
    # although the approval they were waiting for no longer exists.
    async def limit(value):
        planner._history_memo.clear()
        async with alert_db.begin() as db:
            await set_monthly_budget(db, value)
    add(alert_db, "old", "held", "historical_approval_required", retry_count=MAX_PAID_ATTEMPTS)
    asyncio.run(limit(0.0))
    assert run_sweep(alert_db)["owner"] == 1
    asyncio.run(limit(50.0))
    result = run_sweep(alert_db)
    assert result["repaired"] == 1 and result["needs_owner"] == {}
    assert job(alert_db, "old").state == "queued"
    planner._history_memo.clear()


def failed_write(maker, ident, subject="trade", settled=True, feature="trade_story", **extra):
    from app.services.generation.models import ProviderAttempt
    add(maker, ident, "needs_attention", "execution_failed", calls=2, subject=subject, feature=feature, **extra)
    async def attempts():
        async with maker.begin() as db:
            for stage in (1, 2):
                db.add(ProviderAttempt(operation_id=ident, stage=stage, generation=1, request_digest="d",
                    request_json="{}", model="m", state="succeeded" if settled or stage == 1 else "unknown",
                    cost_microusd=1000 if settled or stage == 1 else None))
    asyncio.run(attempts())


def limit(maker, value):
    async def run():
        planner._history_memo.clear()
        async with maker.begin() as db:
            await set_monthly_budget(db, value)
    asyncio.run(run())


def test_a_story_that_failed_its_content_check_is_closed_so_it_can_be_written_again(alert_db):  # noqa: F811
    # Mutation: leave it, and the story has no way forward but the owner's Cancel.
    failed_write(alert_db, "bad")
    limit(alert_db, 0.0)
    assert run_sweep(alert_db)["owner"] == 1 and job(alert_db, "bad").state == "needs_attention"
    limit(alert_db, 50.0)
    result = run_sweep(alert_db)
    row = job(alert_db, "bad")
    # Closed only: no request, no allowance. The scheduler admits the rewrite.
    assert result["cleared"] == 1 and result["needs_owner"] == {}
    assert (row.state, row.reason, row.calls, row.max_calls) == ("cancelled", "rewrite_after_failed_check", 2, 2)
    planner._history_memo.clear()


def test_a_third_failed_write_of_the_same_content_goes_to_the_owner(alert_db):  # noqa: F811
    # Mutation: no bound, and one unwritable story is bought again on every refresh.
    limit(alert_db, 50.0)
    add(alert_db, "first", "cancelled", "owner_cancelled", calls=2, subject="trade", feature="trade_story")
    add(alert_db, "second", "cancelled", "owner_cancelled", calls=2, subject="trade", feature="trade_story")
    failed_write(alert_db, "third")
    result = run_sweep(alert_db)
    assert result["owner"] == 1 and job(alert_db, "third").state == "needs_attention"
    planner._history_memo.clear()


def test_a_failed_write_is_left_alone_when_rewriting_is_unsafe(alert_db):  # noqa: F811
    from app.services.generation.models import GenerationControl
    limit(alert_db, 50.0)
    failed_write(alert_db, "unpaid", subject="a", settled=False)   # an unsettled charge
    assert run_sweep(alert_db)["cleared"] == 0
    assert job(alert_db, "unpaid").state == "needs_attention"
    failed_write(alert_db, "stopped", subject="c")
    async def close():
        async with alert_db.begin() as db:
            (await db.get(GenerationControl, "global")).breakers_json = json.dumps(
                {"trade_story": {"open": True, "probes": 9, "opened_at": stamp()}})
    asyncio.run(close())
    assert run_sweep(alert_db)["cleared"] == 0 and job(alert_db, "stopped").state == "needs_attention"
    planner._history_memo.clear()


def this_season(maker):
    from sqlalchemy import func, select
    from app.services.generation.models import LeagueSeason
    async def run():
        async with maker() as db:
            return await db.scalar(select(func.max(LeagueSeason.season)))
    return asyncio.run(run())


def test_a_failed_weekly_recap_is_closed_for_rewriting_instead_of_waiting_for_approval(alert_db):  # noqa: F811
    # Mutation: keep it on the owner's list, which is where ten of them sat.
    year = this_season(alert_db)
    failed_write(alert_db, "recap", subject="a", feature="analyst", payload_json=json.dumps({"season": year, "week": 5}))
    # A recap of a season that ended is never rewritten by itself.
    failed_write(alert_db, "ended", subject="b", feature="analyst", payload_json=json.dumps({"season": year - 1, "week": 5}))
    limit(alert_db, 50.0)
    result = run_sweep(alert_db)
    assert result["cleared"] == 1 and result["owner"] == 1
    assert (job(alert_db, "recap").state, job(alert_db, "recap").reason) == ("cancelled", REWRITE)
    assert job(alert_db, "ended").state == "needs_attention"
    planner._history_memo.clear()


def test_a_failed_weekly_recap_with_no_monthly_limit_stays_with_the_owner(alert_db):  # noqa: F811
    # Mutation: rewrite without a limit, and catching up could spend without bound.
    failed_write(alert_db, "recap", subject="a", feature="analyst",
                 payload_json=json.dumps({"season": this_season(alert_db), "week": 5}))
    limit(alert_db, 0.0)
    assert run_sweep(alert_db)["cleared"] == 0
    assert job(alert_db, "recap").state == "needs_attention"


def test_a_job_stopped_by_a_spending_limit_continues_a_day_later_without_the_owner(alert_db):  # noqa: F811
    # Mutation: leave it for the owner, so every month's limit strands work for good.
    add(alert_db, "capped", "held", "legacy_budget_reached", subject="s", feature="trade_story")
    first = run_sweep(alert_db, later=60)
    assert first["waiting"] == 1 and first["needs_owner"] == {}
    assert run_sweep(alert_db, later=2 * 86400)["repaired"] == 1
    assert job(alert_db, "capped").state == "queued"



def test_a_request_with_no_known_price_logs_what_could_not_be_priced_and_no_content(alert_db, caplog):  # noqa: F811
    # Mutation: log nothing, and the one field the price rules lack stays unknown for good.
    from app.services.generation.models import ProviderAttempt
    add(alert_db, "odd", "needs_attention", "pricing_unknown", calls=1, feature="gm_rating_blurb")
    async def attempt():
        async with alert_db.begin() as db:
            db.add(ProviderAttempt(operation_id="odd", stage=1, generation=1, request_digest="d", request_json="{}",
                model="m", state="succeeded", usage_json=json.dumps({"input_tokens": 9, "new_field": {"a": 1}}),
                receipt_json=json.dumps({"status": 200, "headers": {},
                    "body": json.dumps({"model": "m-2", "content": [{"text": "private prose"}]})})))
    asyncio.run(attempt())
    with caplog.at_level("WARNING"):
        assert run_sweep(alert_db)["owner"] == 1
    line = next(r.getMessage() for r in caplog.records if "unpriced request" in r.getMessage())
    assert "answered_model=m-2" in line and "'input_tokens': 9" in line and "'new_field': ['a']" in line
    assert "private prose" not in line
