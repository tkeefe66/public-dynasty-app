"""Every saved level that held the Weekly Analyst back is set to automatic."""
import importlib.util
import json
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, select

from app.db.base import Base
from app.services.generation.models import GenerationAudit, GenerationPolicy
from app.services.generation.policy import Policy, effective


def test_manual_disabled_and_paused_become_automatic_and_nothing_else_moves():
    # Mutation: change only the app level, and one league's own manual setting still wins.
    path = Path(__file__).parents[1] / "migrations/versions/0025_analyst_automatic.py"
    spec = importlib.util.spec_from_file_location("analyst_automatic_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    full = Policy(paused=False).model_dump()  # analyst defaults to manual
    already = json.loads(json.dumps(full))
    already["features"]["analyst"]["mode"] = "automatic"
    saved = {"app": {"paused": False}, "profile:keeper": full, "series:on": already,
             "series:paused": {"features": {"analyst": {"mode": "automatic", "paused": True}}},
             "series:silent": {"features": {"trade_story": {"mode": "manual"}}}}
    with engine.begin() as conn:
        for scope, value in saved.items():
            conn.execute(GenerationPolicy.__table__.insert().values(scope=scope, revision=3, value_json=json.dumps(value)))
        for _ in range(2):  # running twice changes nothing more
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
        rows = {row["scope"]: row for row in conn.execute(select(GenerationPolicy.__table__)).mappings().all()}
        values = {scope: json.loads(row["value_json"]) for scope, row in rows.items()}
        for scope in ("app", "profile:keeper", "series:paused"):
            assert values[scope]["features"]["analyst"]["mode"] == "automatic"
            assert values[scope]["features"]["analyst"]["paused"] is False and rows[scope]["revision"] == 4
        assert values["app"]["paused"] is False
        assert values["profile:keeper"]["features"]["trade_story"] == full["features"]["trade_story"]
        for scope in ("series:on", "series:silent"):
            assert values[scope] == saved[scope] and rows[scope]["revision"] == 3
        merged = effective([(scope, values[scope]) for scope in ("app", "profile:keeper", "series:silent")])
        assert merged["policy"]["features"]["analyst"]["mode"] == "automatic"
        assert merged["policy"]["features"]["trade_story"]["mode"] == "manual"
        audits = conn.execute(select(GenerationAudit.__table__)).mappings().all()
        assert sorted(row["target"] for row in audits) == ["app", "profile:keeper", "series:paused"]
