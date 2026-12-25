"""One email when self-repair is out of options; silence otherwise."""
import asyncio
import json

from app.db.models import User
from app.repositories.app_settings import get_setting
from app.services.generation import owner_alert
from app.services.generation.owner_alert import MIN_GAP, maybe_send

from tests.test_generation_admin import admin_db as alert_db  # noqa: F401

A = {"job:a": "Trade stories: failed after every automatic try"}
T = 10 ** 9
AB = {**A, "job:b": "Weekly Analyst: failed after every automatic try"}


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
    assert "1 thing needs you" in text and "try again" in text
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
