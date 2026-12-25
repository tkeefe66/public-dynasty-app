"""The saved limits table stays readable through upgrades and restores."""
import asyncio

import pytest
from sqlalchemy import func, select

from app.services.generation.recap_models import RecapBudgetPolicy
from tests.test_generation_postgres import pgmaker  # noqa: F401

def test_sqlite_migration_roundtrip_preserves_old_records(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from pathlib import Path
    from sqlalchemy import create_engine, text
    api = Path(__file__).resolve().parents[1]
    path = tmp_path / "migration.db"
    monkeypatch.setenv("TRADE_GRADER_DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    config = Config(str(api / "alembic.ini"))
    config.set_main_option("script_location", str(api / "migrations"))
    command.upgrade(config, "0010_generation_submissions")
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as db:
        db.execute(text("INSERT INTO users (id, google_sub, email, is_admin) VALUES ('preserved', 'preserved', 'test@local', 0)"))
        db.execute(text("INSERT INTO league_memberships (id, user_id, league_id) VALUES ('membership', 'preserved', 'synthetic')"))
        db.execute(text("INSERT INTO provider_attempts (id, operation_id, stage, generation, request_digest, request_json, model, state, usage_state, usage_json, pricing_json, provider_request_id, error_code, created_at, settled_at) VALUES ('receipt','old',1,1,'hash','{}','synthetic','unknown','unknown','{}','{}','','',1,0)"))
        before = {table: db.execute(text(f"SELECT * FROM {table}")).all()
                  for table in ("users", "league_memberships", "provider_attempts")}
    command.upgrade(config, "0011_recap_budget")
    command.downgrade(config, "0010_generation_submissions")
    command.upgrade(config, "0011_recap_budget")
    with engine.connect() as db:
        for table, rows in before.items():
            assert db.execute(text(f"SELECT * FROM {table}")).all() == rows
        assert db.execute(text("SELECT count(*) FROM recap_budget_policies")).scalar() == 0
    engine.dispose()


@pytest.mark.asyncio
async def test_postgres_budget_migration_roundtrip(pgmaker, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from pathlib import Path
    from sqlalchemy import text
    from app.db.base import Base
    monkeypatch.setenv("TRADE_GRADER_DATABASE_URL", pgmaker.kw["bind"].url.render_as_string(hide_password=False))
    api = Path(__file__).resolve().parents[1]
    config = Config(str(api / "alembic.ini"))
    config.set_main_option("script_location", str(api / "migrations"))
    async with pgmaker.kw["bind"].begin() as db:
        await db.run_sync(Base.metadata.drop_all)
        await db.execute(text("DROP TABLE IF EXISTS alembic_version"))
    await asyncio.to_thread(command.upgrade, config, "0010_generation_submissions")
    async with pgmaker.kw["bind"].begin() as db:
        await db.execute(text("INSERT INTO users (id,google_sub,email,is_admin,created_at,updated_at) VALUES ('preserved','preserved','test@local',false,now(),now())"))
        await db.execute(text("INSERT INTO league_memberships (id,user_id,league_id,added_at) VALUES ('membership','preserved','synthetic',now())"))
        await db.execute(text("INSERT INTO provider_attempts (id,operation_id,stage,generation,request_digest,request_json,model,state,usage_state,usage_json,pricing_json,provider_request_id,error_code,created_at,settled_at) VALUES ('receipt','old',1,1,'hash','{}','synthetic','unknown','unknown','{}','{}','','',1,0)"))
        before = {table: (await db.execute(text(f"SELECT * FROM {table}"))).all()
                  for table in ("users", "league_memberships", "provider_attempts")}
    await asyncio.to_thread(command.upgrade, config, "0011_recap_budget")
    await asyncio.to_thread(command.downgrade, config, "0010_generation_submissions")
    await asyncio.to_thread(command.upgrade, config, "0011_recap_budget")
    async with pgmaker() as db:
        for table, rows in before.items():
            assert (await db.execute(text(f"SELECT * FROM {table}"))).all() == rows
        assert await db.scalar(select(func.count()).select_from(RecapBudgetPolicy)) == 0
