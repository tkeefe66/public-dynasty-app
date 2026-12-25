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
from app.services.generation.models import GenerationAudit
from sqlalchemy import create_engine, select


@pytest.mark.parametrize("before", [None, "10.0", "0"])
def test_the_saved_monthly_limit_becomes_fifty_and_is_audited(before):
    path = Path(__file__).parents[1] / "migrations/versions/0026_one_monthly_limit.py"
    spec = importlib.util.spec_from_file_location("one_monthly_limit", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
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
async def test_videos_are_off_unless_the_server_turns_them_on(maker, monkeypatch):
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
    assert get_settings().videos_enabled is False
    monkeypatch.setattr(media_worker, "get_sessionmaker", forbidden)
    monkeypatch.setattr(media_worker, "parse", body)
    monkeypatch.setattr(workflow, "reconcile_media_receipts", settled)
    monkeypatch.setattr("app.services.recap_video.video_scope.apply", forbidden)
    worker = SimpleNamespace(worker_id="w", capabilities=["render"])
    assert await media_worker.demand(worker) == {"needed": False}
    assert await media_worker.claim(None, worker) is None
    await workflow.advance_media(maker)
