"""Synthetic full season: missing one game must fail independent qualification."""
import csv
import io
import json

import pytest

from sleeper_dynasty.api.nfl_schedule import NFL_TEAMS


def season_sources():
    teams = sorted(NFL_TEAMS)
    rows, events = [], []
    for week in range(1, 18):
        rotated = teams[1:]
        rotated = rotated[week-1:] + rotated[:week-1]
        ring = [teams[0], *rotated]
        for j in range(16):
            home, away = ring[j], ring[-j-1]
            ident = f"synthetic-{week}-{j}"
            rows.append(dict(game_id=ident, season=2026, game_type="REG", week=week,
                gameday="2026-10-11", gametime="13:00", home_team=home, away_team=away, espn=ident))
            events.append({"id": ident, "season": {"year": 2026, "type": 2}, "week": {"number": week},
                "date": "2026-10-11T17:00:00Z", "competitions": [{"date": "2026-10-11T17:00:00Z", "competitors": [
                    {"homeAway": "home", "team": {"abbreviation": home}},
                    {"homeAway": "away", "team": {"abbreviation": away}}]}]})
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=rows[0])
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode(), json.dumps({"events": events}).encode()


def test_qualifies_full_season_and_persists_original_bytes_crosswalk():
    from sleeper_dynasty.api.nfl_inventory import qualify_inventory
    raw, second = season_sources()
    result = qualify_inventory(raw, [second], 2026)
    assert len(result["games"]) == 272
    assert result["source_bytes"]["nflverse"].encode() == raw
    assert result["source_bytes"]["espn"][0].encode() == second
    assert result["games"][0]["source_id"].startswith("synthetic-")


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "teams", "week", "schema"])
def test_partial_or_conflicting_second_source_never_qualifies(mutation):
    from sleeper_dynasty.api.nfl_inventory import qualify_inventory, InventoryUnqualified
    raw, second = season_sources()
    payload = json.loads(second)
    if mutation == "missing":
        payload["events"].pop()
    elif mutation == "duplicate":
        payload["events"].append(payload["events"][0])
    elif mutation == "teams":
        payload["events"][0]["competitions"][0]["competitors"][0]["team"]["abbreviation"] = "NO"
    elif mutation == "week":
        payload["events"][0]["week"]["number"] = 18
    else:
        raw = b"unexpected,schema\n1,2\n"
    with pytest.raises(InventoryUnqualified, match="schedule_inventory_unqualified"):
        qualify_inventory(raw, [json.dumps(payload).encode()], 2026)


def test_scores_do_not_change_schedule_revision():
    from sleeper_dynasty.api.nfl_inventory import qualify_inventory
    raw, second = season_sources()
    payload = json.loads(second)
    payload["events"][0]["status"] = {"type": {"completed": True}}
    assert qualify_inventory(raw, [second], 2026)["revision"] == qualify_inventory(
        raw, [json.dumps(payload).encode()], 2026)["revision"]


# --- ESPN unreachable: nflverse results stand in ---------------------------
import asyncio
from datetime import datetime

import httpx

INVENTORY = [
    {"event_id": "e1", "week": 4, "home": "BUF", "away": "NE", "kickoff": "2026-10-11T17:00Z"},
    {"event_id": "e2", "week": 4, "home": "LAR", "away": "WSH", "kickoff": "2026-10-11T20:25Z"},
    {"event_id": "e3", "week": 5, "home": "KC", "away": "DEN", "kickoff": "2026-10-18T17:00Z"},
]
AFTER = 1_800_000_000.0  # long after every kickoff above


def results_csv(rows):
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=["season", "game_type", "week", "espn", "home_team",
                                             "away_team", "home_score", "away_score"])
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode()


def week4(**second):
    return results_csv([
        dict(season=2026, game_type="REG", week=4, espn="e1", home_team="BUF", away_team="NE",
             home_score=24, away_score=17),
        {**dict(season=2026, game_type="REG", week=4, espn="e2", home_team="LA", away_team="WAS",
                home_score="", away_score=""), **second},
        dict(season=2026, game_type="REG", week=5, espn="e3", home_team="KC", away_team="DEN",
             home_score=30, away_score=3)])


def test_results_mark_only_scored_games_final_and_keep_inventory_identity():
    from sleeper_dynasty.api.nfl_inventory import results_evidence
    evidence = results_evidence(week4(), 2026, 4, INVENTORY, AFTER)
    games = {g["event_id"]: g for g in evidence["games"]}
    assert set(games) == {"e1", "e2"}
    assert (games["e1"]["completed"], games["e1"]["status"], games["e1"]["state"]) == (True, "STATUS_FINAL", "post")
    assert (games["e2"]["completed"], games["e2"]["status"]) == (False, "STATUS_SCHEDULED")
    # nflverse spells these LA / WAS; the inventory's spelling is what is kept.
    assert (games["e2"]["home"], games["e2"]["away"], games["e2"]["kickoff"]) == ("LAR", "WSH", "2026-10-11T20:25Z")
    assert evidence["fallback"] == "nflverse_results"


def test_a_score_too_soon_after_kickoff_is_not_a_final():
    from sleeper_dynasty.api.nfl_inventory import results_evidence
    kickoff = datetime.fromisoformat("2026-10-11T17:00+00:00").timestamp()
    early = results_evidence(week4(), 2026, 4, INVENTORY, kickoff + 3600)
    assert not any(g["completed"] for g in early["games"])


@pytest.mark.parametrize("rows", [
    week4(espn="other"),                # a game the inventory does not know
    week4(home_team="SEA"),             # same game, different competitors
    results_csv([]),                    # nothing for the week
])
def test_results_that_disagree_with_the_inventory_raise(rows):
    from sleeper_dynasty.api.nfl_inventory import results_evidence
    with pytest.raises(ValueError):
        results_evidence(rows, 2026, 4, INVENTORY, AFTER)


def _refused(season, week):
    request = httpx.Request("GET", "https://example.invalid")
    raise httpx.HTTPStatusError("403", request=request, response=httpx.Response(403, request=request))


def test_unreachable_scoreboard_falls_back_only_with_an_inventory(monkeypatch):
    from sleeper_dynasty.api import nfl_inventory

    async def csv_source():
        return week4(), "stamp"

    async def refused(season, week):
        _refused(season, week)
    monkeypatch.setattr(nfl_inventory, "_schedule_csv", csv_source)
    evidence = asyncio.run(nfl_inventory.week_evidence(refused, 2026, 4, {"games": INVENTORY}))
    assert evidence["fallback"] == "nflverse_results" and evidence["provider_timestamp"] == "stamp"
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(nfl_inventory.week_evidence(refused, 2026, 4, None))


def test_reachable_scoreboard_is_used_and_its_own_errors_are_not_masked(monkeypatch):
    from sleeper_dynasty.api import nfl_inventory

    async def never():
        raise AssertionError("fallback must not be consulted")
    monkeypatch.setattr(nfl_inventory, "_schedule_csv", never)

    async def answers(season, week):
        return {"games": ["primary"]}

    async def malformed(season, week):
        raise ValueError("scoreboard events missing")
    assert asyncio.run(nfl_inventory.week_evidence(answers, 2026, 4, {"games": INVENTORY})) == {"games": ["primary"]}
    with pytest.raises(ValueError):
        asyncio.run(nfl_inventory.week_evidence(malformed, 2026, 4, {"games": INVENTORY}))


def _network(monkeypatch, espn_status):
    """Count real requests per host; ESPN answers with ``espn_status``."""
    from sleeper_dynasty.api import nfl_inventory, nfl_schedule

    calls = []
    raw, second = season_sources()
    half = json.loads(second)["events"]

    def handler(request):
        calls.append(request.url.host)
        if "espn" not in request.url.host:
            return httpx.Response(200, content=raw)
        if espn_status[0] != 200:
            return httpx.Response(espn_status[0])
        return httpx.Response(200, json={"events": half if request.url.params["dates"] == "2026" else []})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setitem(nfl_schedule._espn, "retry_at", 0.0)
    monkeypatch.setattr(nfl_inventory, "_results", {"at": 0.0, "body": b"", "stamp": ""})
    return nfl_inventory, nfl_schedule, calls


def test_espn_refusal_is_asked_once_and_reported_once(monkeypatch, caplog):
    """Production sent ESPN about 1,000 calls a day for three weeks of 403s."""
    status = [403]
    inventory, schedule, calls = _network(monkeypatch, status)

    async def refreshes():
        for _ in range(5):
            with pytest.raises(httpx.HTTPError):  # the type every fallback catches
                await inventory.fetch_inventory(2026)
            with pytest.raises(httpx.HTTPError):
                await inventory.week_evidence(schedule.fetch_week_evidence, 2026, 4, None)
    with caplog.at_level("INFO"):
        asyncio.run(refreshes())
    assert sum("espn" in host for host in calls) == 1
    assert sum("espn" not in host for host in calls) == 1
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1

    # The hourly probe finds it back, and normal qualification resumes.
    status[0] = 200
    schedule._espn["retry_at"] = 0.0
    assert len(asyncio.run(inventory.fetch_inventory(2026))["games"]) == 272
    assert not schedule.espn_paused()


def test_games_file_is_shared_between_refreshes(monkeypatch):
    inventory, _, calls = _network(monkeypatch, [200])

    async def twice():
        await inventory.fetch_inventory(2026)
        await inventory.fetch_inventory(2026)
    asyncio.run(twice())
    assert sum("espn" not in host for host in calls) == 1


def test_a_reachable_espn_that_disagrees_still_never_falls_back(monkeypatch):
    from sleeper_dynasty.api.nfl_inventory import InventoryUnqualified
    inventory, schedule, _ = _network(monkeypatch, [200])
    raw, second = season_sources()
    monkeypatch.setattr(inventory, "_results", {
        "at": __import__("time").monotonic(), "body": raw.replace(b"synthetic-1-0", b"synthetic-9-9"), "stamp": ""})
    with pytest.raises(InventoryUnqualified):
        asyncio.run(inventory.fetch_inventory(2026))
    assert not schedule.espn_paused()
