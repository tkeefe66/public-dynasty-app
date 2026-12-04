"""A saved Weekly Analyst limit of two requests becomes four; nothing else moves."""
import importlib.util
import json
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, select

from app.db.base import Base
from app.services.generation.models import GenerationAudit, GenerationPolicy
from app.services.generation.policy import Policy


def test_only_a_limit_of_two_is_raised_and_it_is_audited_once():
    path = Path(__file__).parents[1] / "migrations/versions/0024_analyst_one_correction.py"
    spec = importlib.util.spec_from_file_location("analyst_limit_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    saved = {}
    for scope, calls in (("app", 2), ("series:four", 4), ("series:six", 6)):
        value = Policy(paused=False).model_dump()
        value["features"]["analyst"]["max_calls"] = calls
        saved[scope] = value
    saved["series:partial"] = {"paused": True}
    with engine.begin() as conn:
        for scope, value in saved.items():
            conn.execute(GenerationPolicy.__table__.insert().values(scope=scope, revision=7, value_json=json.dumps(value)))
        for _ in range(2):  # running twice changes nothing more
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
        rows = {row["scope"]: row for row in conn.execute(select(GenerationPolicy.__table__)).mappings().all()}
        expected = json.loads(json.dumps(saved["app"]))
        expected["features"]["analyst"]["max_calls"] = 4
        assert json.loads(rows["app"]["value_json"]) == expected and rows["app"]["revision"] == 8
        Policy.model_validate(expected)
        for scope in ("series:four", "series:six", "series:partial"):
            assert json.loads(rows[scope]["value_json"]) == saved[scope] and rows[scope]["revision"] == 7
        audits = conn.execute(select(GenerationAudit.__table__)).mappings().all()
        assert [row["target"] for row in audits] == ["app"]
