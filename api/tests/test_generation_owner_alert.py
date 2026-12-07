"""One email when self-repair is out of options; silence otherwise."""
import asyncio
import json

from app.db.models import User
from app.repositories.app_settings import get_setting, set_monthly_budget
from app.services.generation import owner_alert, planner
from app.services.generation.models import stamp
from app.services.generation.owner_alert import MIN_GAP, maybe_send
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
