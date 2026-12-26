"""The owner's admin page: on or off, what failed, try again. Nothing to approve."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from app.auth.deps import get_current_user, require_admin
from app.db.session import get_db
from app.services.generation import self_repair
from app.services.generation.commands import OWNER_RETRY
from app.services.generation.models import (
    ContentArtifact, GenerationControl, GenerationOperation, GenerationOutbox)

from tests.test_generation_gateway import seed_job

URL = "/api/admin/generation"


@pytest.fixture
def admin_db(app, maker):
    asyncio.run(seed_job(maker))
    async def isolated():
        async with maker.begin() as db:
            yield db
    app.dependency_overrides[get_db] = isolated
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(id="owner", is_admin=True)
    yield maker
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture(autouse=True)
def execution_epoch(monkeypatch):
    monkeypatch.setenv("TRADE_GRADER_GENERATION_EXECUTION_EPOCH", "test-epoch")
    self_repair.STATUS.clear()
    yield
    self_repair.STATUS.clear()


def change(maker, model, ident, **values):
    async def run():
        async with maker.begin() as db:
            row = await db.get(model, ident)
            for key, value in values.items():
                setattr(row, key, value)
    asyncio.run(run())


def test_only_the_owner_can_read_or_change_writing(client, app, admin_db):
    app.dependency_overrides.pop(require_admin)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="member", is_admin=False)
    assert client.get(URL).status_code == 403
    assert client.post(URL + "/writing", json={"on": False}).status_code == 403
    assert client.post(URL + "/try-again", json={"id": "job"}).status_code == 403


def test_one_switch_turns_writing_off_and_on(client, admin_db):
    assert client.get(URL).json()["writing_on"] is True
    assert client.post(URL + "/writing", json={"on": False}).json()["writing_on"] is False
    assert client.get(URL).json()["writing_on"] is False
    assert client.post(URL + "/writing", json={"on": True}).json()["writing_on"] is True


def test_a_server_setting_that_keeps_writing_off_is_said_plainly(client, admin_db, monkeypatch):
    # Mutation: show a switch that silently does nothing.
    monkeypatch.setenv("TRADE_GRADER_GENERATION_EXECUTION_EPOCH", "")
    from app.config import get_settings
    get_settings.cache_clear() if hasattr(get_settings, "cache_clear") else None
    assert client.get(URL).json()["server_paused"] is True
    response = client.post(URL + "/writing", json={"on": True})
    assert response.status_code == 409 and "TRADE_GRADER_GENERATION_EXECUTION_EPOCH" in response.json()["detail"]


def test_a_restored_database_cannot_be_switched_on_under_the_old_epoch(client, admin_db):
    # It may have forgotten work that was already paid for.
    change(admin_db, GenerationControl, "global", hold="restore_quarantine")
    assert client.post(URL + "/writing", json={"on": True}).status_code == 409
    assert client.post(URL + "/writing", json={"on": False}).status_code == 200
    async def held():
        async with admin_db() as db:
            return (await db.get(GenerationControl, "global")).hold
    assert asyncio.run(held()) == "restore_quarantine"


def test_what_failed_is_listed_in_words_and_try_again_starts_it_over(client, admin_db):
    change(admin_db, GenerationOperation, "job", state="needs_attention", reason="execution_failed",
        payload_json=json.dumps({"facts": {"sides": [{"owner_name": "Alice"}, {"owner_name": "Bob"}]}}))
    assert client.get(URL).json()["failed"] == []  # still being retried, so nothing to do
    self_repair.STATUS["slow"] = ["job"]
    assert [row["automatic"] for row in client.get(URL).json()["failed"]] == [True]
    self_repair.STATUS.update(failed=["job"], slow=[])
    (row,) = client.get(URL).json()["failed"]
    assert (row["id"], row["about"], row["feature"]) == ("job", "Alice and Bob", "trade_story")
    assert row["automatic"] is False
    assert "fact check" in row["cause"]
    assert client.post(URL + "/try-again", json={"id": "job"}).json() == {"id": "job", "state": "queued"}
    assert client.get(URL).json()["failed"] == []
    async def saved():
        async with admin_db() as db:
            return await db.get(GenerationOperation, "job")
    row = asyncio.run(saved())
    assert (row.state, row.reason) == ("cancelled", OWNER_RETRY)
    # A second click on an old page changes nothing.
    assert client.post(URL + "/try-again", json={"id": "job"}).status_code == 409


def test_try_again_republishes_saved_writing_without_a_new_request(client, admin_db):
    async def seed():
        async with admin_db.begin() as db:
            db.add(ContentArtifact(id="saved", series_id="series", league_id="synthetic", subject="s", feature="analyst",
                payload_json='{"season":2026,"week":4}', digest="d", provenance="generated", facts_json="{}"))
            db.add(GenerationOutbox(id="projection", key="artifact:saved", kind="artifact",
                payload_json="{}", error="projection_failed"))
    asyncio.run(seed())
    assert client.post(URL + "/try-again", json={"id": "projection"}).json()["state"] == "publishing"
    assert client.post(URL + "/try-again", json={"id": "projection"}).status_code == 409


def test_the_removed_admin_routes_are_gone(client, admin_db):
    for path in ("campaigns/preview", "campaigns/apply", "control", "jobs/job", "recap-budgets/series", "policy/app"):
        assert client.post(f"{URL}/{path}", json={}).status_code in (404, 405), path
    assert client.get("/api/admin/recap/episodes").status_code == 404
