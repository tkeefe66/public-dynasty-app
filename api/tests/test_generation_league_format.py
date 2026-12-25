"""A Yahoo league whose format Yahoo does not state still gets its writing."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from app.services.generation.models import (
    LeagueSeason,
    LeagueSeries,
    stamp,
)
from app.services.generation.registry import register_entry
from app.services.generation.store import dump

from sleeper_dynasty.api.yahoo import YahooAdapter
from sleeper_dynasty.engine.capabilities import (
    capabilities_to_dict,
    derive_capabilities,
)

LEAGUE = "470.l.100000001"


async def provider_entry(*, format=None, league_id=LEAGUE, season=2026):
    # Captured anonymized Yahoo settings envelope, with just the absent format
    # flags removed to reproduce the production omission. All parsing stays real.
    path = Path(__file__).parents[2] / "tests/fixtures/yahoo/league_settings.json"
    payload = json.loads(path.read_text())
    meta, settings_node = payload["fantasy_content"]["league"]
    meta.update(league_key=league_id, season=str(season))
    settings = settings_node["settings"][0]
    settings.pop("is_keeper_league", None)
    settings.pop("uses_roster_import", None)
    if format:
        settings["is_keeper_league"] = "1" if format == "keeper" else "0"
        settings["uses_roster_import"] = "0"
    adapter = YahooAdapter("synthetic-token", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=payload)))
    try:
        league, _ = await adapter.get_league(league_id)
    finally:
        await adapter.close()
    return SimpleNamespace(league_id=league_id,
        chain=[{"league_id": league_id, "season": season, "format_verified": league.format_verified}],
        capabilities=capabilities_to_dict(derive_capabilities(league,
            chain_length=2, observed_pick_assets=False)),
        league_name_by_id={league_id: league.name}, league_season_by_id={league_id: season},
        generation_period={"season": season, "week": 6})


async def saved_answer(db, row, format="keeper"):
    """What an owner answered on the old admin page; it still fills the gap."""
    evidence = json.loads(row.evidence_json)
    evidence["owner_format_confirmation"] = {"format": format, "actor_id": "owner", "confirmed_at": stamp(),
        "league_id": LEAGUE, "provider_key": row.provider_key, "season": row.season, "status": "confirmed"}
    row.evidence_json = dump(evidence)


@pytest.mark.asyncio
async def test_an_unstated_format_does_not_stop_a_league(maker):
    # Mutation: wait for someone to confirm the format, which left leagues with no writing.
    async with maker.begin() as db:
        row = await register_entry(db, await provider_entry(), verified=True)
        assert row.verified_at > 0
        assert json.loads(row.evidence_json)["format_verified"] is False
        assert json.loads(row.capabilities_json)["format"]


@pytest.mark.asyncio
async def test_a_saved_owner_answer_still_fills_the_gap(maker):
    async with maker.begin() as db:
        await saved_answer(db, await register_entry(db, await provider_entry(), verified=True))
        row = await register_entry(db, await provider_entry(), verified=True)
        assert json.loads(row.capabilities_json)["format"] == "keeper" and row.verified_at > 0


@pytest.mark.asyncio
async def test_what_yahoo_states_wins_over_the_saved_answer_and_stops_nothing(maker):
    # Mutation: hold the league as a conflict and wait for the owner to settle it.
    async with maker.begin() as db:
        await saved_answer(db, await register_entry(db, await provider_entry(), verified=True))
        row = await register_entry(db, await provider_entry(format="redraft"), verified=True)
        assert json.loads(row.capabilities_json)["format"] == "redraft" and row.verified_at > 0
        assert (await db.get(LeagueSeries, row.series_id)).hold != "format_conflict"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["legacy", "unknown_caps"])
async def test_a_league_that_was_not_really_read_is_not_verified(maker, invalid):
    async with maker.begin() as db:
        await register_entry(db, await provider_entry(), verified=True)
        entry = await provider_entry()
        if invalid == "unknown_caps":
            entry.capabilities = {}
        assert (await register_entry(db, entry, verified=invalid != "legacy")).verified_at == 0


@pytest.mark.asyncio
async def test_one_yahoo_key_answering_for_two_seasons_is_never_merged(maker):
    # Mutation: overwrite the season and one league's writing lands on another's.
    async with maker.begin() as db:
        await register_entry(db, await provider_entry(), verified=True)
        row = await register_entry(db, await provider_entry(season=2027), verified=True)
        assert row.verified_at == 0
        assert json.loads(row.evidence_json)["identity_conflict"] == "provider_season_changed"
        assert (await db.get(LeagueSeries, row.series_id)).hold == "identity_conflict"
        assert (await db.get(LeagueSeason, LEAGUE)).season == 2026
        assert (await register_entry(db, await provider_entry(format="keeper"), verified=True)).verified_at == 0
