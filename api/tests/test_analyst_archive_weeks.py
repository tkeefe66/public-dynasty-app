"""Which weeks a member is told about, and what is said when one is missing."""
import json

import pytest
import pytest_asyncio

from app.routes.analyst import PENDING_MESSAGES, AnalystArchive, _with_period, analyst_archive
from app.services.analyst_store import AnalystStore
from app.services.generation.models import GenerationPolicy
from app.services.generation.recap_models import RecapEpisode, RecapPublicationControl
from app.services.generation.store import dump
from tests.test_generation_gateway import seed_job

LEAGUE = "synthetic"


def edition(week, **facts):
    return {"season": 2026, "week": week, "league_name": "Synthetic", "edition_type": "roast",
            "generated_at": "2026-12-22T12:00:00Z", "model": "m", "markdown": f"Week {week}", "facts": facts}


def episode(week, **values):
    period = values.pop("period_id", str(week))
    return RecapEpisode(episode_id=f"ep-{period}", series_id="series", league_id=LEAGUE, season=2026,
        week=week, period_id=period, **{"nfl_weeks_json": f"[{week}]", "lifecycle": "held", "hold": "", **values})


@pytest_asyncio.fixture
async def archive(maker, tmp_path, monkeypatch):
    await seed_job(maker)
    monkeypatch.setenv("TRADE_GRADER_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("TRADE_GRADER_RECAP_PUBLICATION_MODE", "database")
    monkeypatch.setenv("TRADE_GRADER_RECAP_SERVING_EPOCH", "test-serving")
    async with maker.begin() as db:
        (await db.get(GenerationPolicy, "app")).value_json = dump({"paused": False,
            "features": {"analyst": {"mode": "automatic"}}})
        db.add(RecapPublicationControl(id="global", epoch="test-serving", reconciliation_digest="test", quarantined=False))
    async def read(*rows):
        async with maker.begin() as db:
            db.add_all(rows)
        async with maker() as db:
            return AnalystArchive.model_validate(await analyst_archive(LEAGUE, db))
    return read


@pytest.mark.asyncio
async def test_missing_playoff_weeks_are_explained_without_private_codes(archive, tmp_path):
    # Mutation: return readable editions only, so a held week silently vanishes.
    AnalystStore(tmp_path).save(LEAGUE, edition(12))
    result = await archive(
        episode(14, lifecycle="correction", hold="recap_facts_changed"),
        episode(15, period_id="playoff:1", round=1, hold="private source https://secret.invalid"),
        episode(17, period_id="playoff:2", round=2, nfl_weeks_json="[16, 17]", hold="round_incomplete"))
    assert [e.week for e in result.editions] == [12]
    assert [(p.week, p.nfl_weeks, p.playoff_round, p.status) for p in result.pending] == [
        (17, [16, 17], 2, "settling"), (15, [15], 1, "checking"),
        (14, [14], None, "correcting"), (13, [13], None, "none")]
    assert "secret" not in result.model_dump_json()
    assert all(p.message == PENDING_MESSAGES[p.status] for p in result.pending)


@pytest.mark.asyncio
async def test_paused_writing_is_not_described_as_being_written(archive, maker):
    # Mutation: promise a recap that the owner has switched off.
    assert (await archive(episode(15, lifecycle="ready"))).pending[0].status == "writing"
    async with maker.begin() as db:
        (await db.get(GenerationPolicy, "app")).value_json = dump({"paused": True})
    assert (await archive()).pending[0].status == "paused"


@pytest.mark.asyncio
async def test_a_status_failure_never_hides_readable_recaps(archive, tmp_path, monkeypatch):
    # Mutation: let the explanation 503 the whole archive.
    AnalystStore(tmp_path).save(LEAGUE, edition(12))
    async def broken(*args):
        raise RuntimeError("synthetic")
    monkeypatch.setattr("app.routes.analyst._pending", broken)
    result = await archive()
    assert [e.week for e in result.editions] == [12] and result.pending == []


def test_two_week_round_keeps_its_weeks_and_evidence_stays_on_the_server():
    # Mutation: ship the evidence packet to the page, or name the round by one week.
    row = _with_period(edition(17, source_snapshot={"nfl_weeks": [16, 17], "round": 3, "scores": "large"}))
    sent = json.loads(AnalystArchive(editions=[row]).model_dump_json())["editions"][0]
    assert (sent["nfl_weeks"], sent["playoff_round"]) == ([16, 17], 3)
    assert not {"facts", "outlook", "lore"} & sent.keys()
