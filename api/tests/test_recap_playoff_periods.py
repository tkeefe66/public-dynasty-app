"""Playoff weeks that production could not read on 2026-12-15, by league shape."""
import copy

import pytest

from app.services.recap_video.periods import build_participants, carried_weeks, scoring_period

POSITIONS = ["QB", "BN"]


def rosters(count):
    return [{"roster_id": i, "owner_id": f"owner-{i}"} for i in range(1, count + 1)]


def week(count, games):
    """games: {matchup_id: {roster_id: points}}; everyone else has no game."""
    where = {rid: (mid, pts) for mid, sides in games.items() for rid, pts in sides.items()}
    return [{"roster_id": i, "matchup_id": where.get(i, (None, None))[0], "points": where.get(i, (None, "0"))[1],
             "custom_points": None, "starters": [f"p{i}"], "players": [f"p{i}"],
             "players_points": {f"p{i}": where.get(i, (None, "0"))[1]}} for i in range(1, count + 1)]


def entry(m, r, t1, t2, w=None, l=None, **extra):
    return {"m": m, "r": r, "t1": t1, "t2": t2, "w": w, "l": l, **extra}


def built(count, scores, bracket, settings, number):
    period = scoring_period(number, settings, bracket)
    period.update(roster_positions=POSITIONS, playoff_type=settings["playoff_type"],
                  playoff_week_start=settings["playoff_week_start"])
    return period, build_participants(rosters(count), scores, bracket, period)


@pytest.mark.parametrize("playoff_type, moves_on, stays", [(0, 3, 4), (1, 4, 3)])
def test_the_higher_score_wins_a_toilet_bowl_game_whoever_advances(playoff_type, moves_on, stays):
    # Mutation: read the losers bracket "w" as the winner of the game.
    bracket = {"ok": True, "winners": [entry(1, 1, 1, 2, 1, 2)],
               "losers": [entry(1, 1, 3, 4, moves_on, stays)]}
    settings = {"playoff_week_start": 15, "playoff_round_type": 0, "playoff_teams": 4, "playoff_type": playoff_type}
    _, result = built(4, {"15": week(4, {1: {1: "120.5", 2: "90.1"}, 2: {3: "80.2", 4: "130.4"}})}, bracket, settings, 15)
    assert result["participant_error"] == ""
    low = next(p for p in result["pairings"] if p["status"] == "consolation")
    assert (low["winner"], low["loser"]) == (4, 3)
    assert low.get("lower_score_advances", False) is (playoff_type == 0)


def test_a_consolation_bracket_that_disagrees_with_the_score_still_holds():
    bracket = {"ok": True, "winners": [entry(1, 1, 1, 2, 1, 2)], "losers": [entry(1, 1, 3, 4, 3, 4)]}
    settings = {"playoff_week_start": 15, "playoff_round_type": 0, "playoff_teams": 4, "playoff_type": 1}
    _, result = built(4, {"15": week(4, {1: {1: "120.5", 2: "90.1"}, 2: {3: "80.2", 4: "130.4"}})}, bracket, settings, 15)
    assert result["participant_error"] == "round_result_conflict"


def two_week_final():
    """Six playoff teams of ten, one-week rounds, a two-week final per bracket:
    the title final is weeks 16 and 17, the toilet bowl final 15 and 16."""
    bracket = {"ok": True, "winners": [entry(1, 1, 5, 10, 5, 10), entry(2, 1, 1, 3, 3, 1),
            entry(3, 2, 9, 5, 9, 5), entry(4, 2, 2, 3, 2, 3), entry(5, 2, 10, 1, 10, 1, p=5),
            entry(6, 3, 9, 2, 9, 2, p=1), entry(7, 3, 5, 3, 5, 3, p=3)],
        "losers": [entry(1, 1, 8, 4, 8, 4), entry(2, 1, 7, 6, 7, 6),
            entry(3, 2, 8, 7, p=1), entry(4, 2, 4, 6, p=3)]}
    settings = {"playoff_week_start": 14, "playoff_round_type": 1, "playoff_teams": 6, "playoff_type": 0}
    return bracket, settings


WEEK_15 = {1: {9: "158.2", 5: "148.6"}, 2: {2: "136.2", 3: "98.8"}, 3: {10: "129.6", 1: "117.7"},
           4: {8: "127.6", 7: "133.1"}, 5: {4: "136.1", 6: "140.3"}}
TITLE = {1: {9: "100.1", 2: "90.1"}, 2: {5: "88.5", 3: "70.1"}}


def finals():
    """Week 16 decides the toilet bowl: 8 overtakes 7 on the two-week total."""
    bracket, settings = two_week_final()
    bracket["losers"][2:] = [entry(3, 2, 8, 7, 7, 8, p=1), entry(4, 2, 4, 6, 4, 6, p=3)]
    scores = {"15": week(10, WEEK_15), "17": week(10, TITLE),
              "16": week(10, {**TITLE, 4: {8: "120.1", 7: "90.1"}, 5: {4: "80.1", 6: "95.1"}})}
    return bracket, settings, scores


def test_a_toilet_bowl_game_that_continues_next_week_is_reported_as_halfway():
    # Mutation: call the week 15 leader the winner, or leave the game out.
    bracket, settings = two_week_final()
    period, result = built(10, {"15": week(10, WEEK_15)}, bracket, settings, 15)
    assert period["nfl_weeks"] == [15] and carried_weeks(bracket, period) == []
    assert result["participant_error"] == ""
    assert {frozenset(p["rosters"]) for p in result["pairings"]} == {frozenset(s) for s in ((9, 5), (2, 3), (10, 1))}
    assert {p["roster_id"] for p in result["participants"] if p["status"] == "other_schedule"} == {4, 6, 7, 8}
    assert [(g["rosters"], g["scores"], g["nfl_weeks"], g["weeks_played"]) for g in result["in_progress"]] == [
        ([8, 7], ["127.6", "133.1"], [15, 16], [15]), ([4, 6], ["136.1", "140.3"], [15, 16], [15])]
    assert not any("winner" in g for g in result["in_progress"])


@pytest.mark.parametrize("number", [16, 17])
def test_a_two_week_toilet_bowl_final_is_in_the_recap_where_it_ends(number):
    # Mutation: total only the weeks of the title final, or keep the week 15 leader.
    bracket, settings, scores = finals()
    period, result = built(10, scores, bracket, settings, number)
    assert (period["period_id"], period["nfl_weeks"], result["participant_error"]) == ("playoff:3", [16, 17], "")
    assert carried_weeks(bracket, period) == [15]
    low = {p["source_id"]: p for p in result["pairings"] if p["status"] == "consolation"}
    assert (low["losers:3"]["winner"], low["losers:3"]["scores"], low["losers:3"]["nfl_weeks"]) == (8, ["247.7", "223.2"], [15, 16])
    assert low["losers:4"]["winner"] == 6
    title = next(p for p in result["pairings"] if p["source_id"] == "winners:6")
    assert title["scores"] == ["200.2", "180.2"] and "nfl_weeks" not in title
    # Week 15 holds only the teams it still decides something for.
    assert {r["roster_id"] for r in result["scores"]["15"]} == {4, 6, 7, 8}
    assert len(result["scores"]["16"]) == 10
    # The saved packet verifies again from its own trimmed rows.
    again = build_participants(result["participants"], result["scores"], result["bracket"], period)
    assert (again["participant_error"], again["pairings"], again["scores"]) == ("", result["pairings"], result["scores"])


def test_the_final_recap_waits_for_the_first_half_of_the_toilet_bowl():
    bracket, settings, scores = finals()
    del scores["15"]
    assert built(10, scores, bracket, settings, 17)[1]["participant_error"] == "round_incomplete"
    bracket, settings, scores = finals()
    scores["15"] = week(10, {**WEEK_15, 4: {8: "127.6", 6: "133.1"}, 5: {4: "136.1", 7: "140.3"}})
    assert built(10, scores, bracket, settings, 17)[1]["participant_error"] == "pairing_conflict"


def edition(count, scores, bracket, settings, number):
    from app.services.recap_video.collector import edition_from_snapshot
    period, result = built(count, scores, bracket, settings, number)
    assert result["participant_error"] == ""
    snapshot = {**period, **result, "league_id": "1", "season": 2025, "rules": settings, "scoring_settings": {},
                "observed_games": [], "expected_games": [], "dispositions": {}}
    return snapshot, edition_from_snapshot(snapshot, generated_at=5000)["facts"]


def test_the_writer_is_told_which_weeks_count_and_never_ranks_across_them():
    # Mutation: rank a weeks 15 and 16 total against weeks 16 and 17 totals.
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    from sleeper_dynasty.llm.recap_score_tables import score_tables
    from sleeper_dynasty.llm.recap_video_tables import video_tables
    bracket, settings, scores = finals()
    snapshot, facts = edition(10, scores, bracket, settings, 17)
    assert len(facts["matchups"]) == 4 and "games_in_progress" not in facts
    row = next(m for m in facts["matchups"] if m["result_source"] == "losers:3")
    assert row["nfl_weeks"] == [15, 16] and "weeks 15 and 16" in row["schedule_note"] and "LOWER" in row["bracket_note"]
    tables = score_tables(facts, below=True)
    assert tables["team_count"] == 4 and len(tables["games_on_other_weeks_not_ranked"]) == 2
    assert "highest_individual_starters" not in tables["starters_by_nfl_week"]["15"]
    claims = compile_claims(snapshot)
    result = next(c for c in claims["claims"] if c["id"] == "result:losers:3")
    assert (result["values"]["score_a"], result["nfl_weeks"]) == ("247.7", [15, 16])
    video = video_tables(claims)
    assert video["team_count"] == 4 and list(video["starters_by_nfl_week"]) == ["16", "17"]

    bracket, settings = two_week_final()
    _, facts = edition(10, {"15": week(10, WEEK_15)}, bracket, settings, 15)
    assert len(facts["matchups"]) == 3
    assert [g["nfl_weeks"] for g in facts["games_in_progress"]] == [[15, 16], [15, 16]]
    assert "nobody has won" in facts["games_in_progress"][0]["note"]


def test_a_week_15_correction_reaches_the_final_recap_only_if_that_game_counts_in_it():
    from app.services.recap_video.readiness import competitive_digest
    bracket, settings, scores = finals()
    before = competitive_digest(edition(10, scores, bracket, settings, 17)[0])
    title_team, toilet_team = copy.deepcopy(scores), copy.deepcopy(scores)
    title_team["15"][8]["points"] = "159.2"
    toilet_team["15"][7]["points"] = "128.6"
    assert competitive_digest(edition(10, title_team, bracket, settings, 17)[0]) == before
    assert competitive_digest(edition(10, toilet_team, bracket, settings, 17)[0]) != before


def test_a_toilet_bowl_longer_than_the_title_bracket_still_gets_every_game():
    """Four playoff teams of eight: title 14 then 15 and 16. Toilet bowl 14, 15, then 16 and 17."""
    bracket = {"ok": True, "winners": [entry(1, 1, 1, 4, 1, 4), entry(2, 1, 2, 3, 2, 3),
            entry(3, 2, 1, 2, 1, 2, p=1), entry(4, 2, 4, 3, 4, 3, p=3)],
        "losers": [entry(1, 1, 5, 6, 5, 6), entry(2, 1, 7, 8, 7, 8), entry(3, 2, 5, 7, 5, 7), entry(4, 2, 6, 8, 6, 8),
            entry(5, 3, 5, 6, 5, 6, p=1), entry(6, 3, 7, 8, 7, 8, p=3)]}
    settings = {"playoff_week_start": 14, "playoff_round_type": 1, "playoff_teams": 4, "playoff_type": 1}
    title = {1: {1: "100.1", 2: "90.1"}, 2: {4: "100.1", 3: "90.1"}}
    last = {3: {5: "100.1", 6: "90.1"}, 4: {7: "100.1", 8: "90.1"}}
    scores = {"15": week(8, {**title, 3: {5: "100.1", 7: "90.1"}, 4: {6: "100.1", 8: "90.1"}}),
              "16": week(8, {**title, **last}), "17": week(8, last)}
    period, result = built(8, scores, bracket, settings, 16)
    assert (period["nfl_weeks"], result["participant_error"]) == ([15, 16], "")
    assert {p["source_id"]: p.get("nfl_weeks") for p in result["pairings"]} == {
        "winners:3": None, "winners:4": None, "losers:3": [15], "losers:4": [15]}
    assert [g["source_id"] for g in result["in_progress"]] == ["losers:5", "losers:6"]
    period, result = built(8, scores, bracket, settings, 17)
    assert (period["period_id"], period["nfl_weeks"], carried_weeks(bracket, period)) == ("playoff:3", [17], [16])
    assert result["participant_error"] == ""
    assert [(p["source_id"], p["scores"], p["nfl_weeks"]) for p in result["pairings"]] == [
        ("losers:5", ["200.2", "180.2"], [16, 17]), ("losers:6", ["200.2", "180.2"], [16, 17])]
    assert {p["status"] for p in result["participants"][:4]} == {"season_finished"}
    with pytest.raises(ValueError, match="season_finished"):
        scoring_period(18, settings, bracket)


def test_a_straddling_team_paired_with_anyone_else_is_still_a_conflict():
    bracket, settings = two_week_final()
    scores = {"15": week(10, {1: {9: "158.2", 8: "148.6"}, 2: {2: "136.2", 3: "98.8"}, 3: {10: "129.6", 1: "117.7"},
                              4: {5: "127.6", 7: "133.1"}, 5: {4: "136.1", 6: "140.3"}})}
    _, result = built(10, scores, bracket, settings, 15)
    assert result["participant_error"] == "pairing_conflict"


def test_teams_in_neither_bracket_are_not_scheduled_unless_they_played():
    # Mutation: call every team outside both brackets unknown and hold the week.
    bracket = {"ok": True, "winners": [entry(1, 1, 1, 2, 1, 2)], "losers": [entry(1, 1, 3, 4, 3, 4)]}
    settings = {"playoff_week_start": 15, "playoff_round_type": 0, "playoff_teams": 4, "playoff_type": 1}
    games = {1: {1: "120.5", 2: "90.1"}, 2: {3: "130.2", 4: "80.4"}}
    _, result = built(6, {"15": week(6, games)}, bracket, settings, 15)
    assert [p["status"] for p in result["participants"]][4:] == ["not_scheduled", "not_scheduled"]
    _, played = built(6, {"15": week(6, {**games, 3: {5: "1.1", 6: "2.2"}})}, copy.deepcopy(bracket), settings, 15)
    assert played["participant_error"] == "participant_status_unknown"


@pytest.mark.asyncio
async def test_collection_reads_the_first_half_of_a_game_that_ends_in_the_final(maker, tmp_path, monkeypatch):
    # Mutation: fetch only the title final's own weeks.
    import json
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone
    from sqlalchemy import select
    from app.services.generation.models import LeagueSeason
    from app.services.generation.recap_models import RecapObservation
    from app.services.generation.store import dump
    from app.services.recap_video.collector import collect_recap
    from tests.recap_fixtures import install_recap_policy
    from tests.test_generation_gateway import seed_job
    monkeypatch.setenv("TRADE_GRADER_ADMIN_EMAILS", "owner@test.local")
    install_recap_policy(monkeypatch)
    bracket, settings, scores = finals()
    games = [{"event_id": f"g{w}", "home": "BUF", "away": "NE", "week": w, "gameday": day, "kickoff": day + "T18:00:00Z"}
             for w, day in ((16, "2026-12-27"), (17, "2027-01-03"))]

    async def inventory(season):
        return {"season": season, "version": "v1", "revision": "r1", "games": games, "source_bytes": {}, "provenance": {}}

    async def scoreboard(season, number):
        return {"games": [{**g, "status": "STATUS_FINAL", "completed": True, "state": "post"} for g in games if g["week"] == number],
                "raw": "x", "source": "x", "provider_timestamp": "x"}
    monkeypatch.setattr("app.services.recap_video.collector.fetch_inventory", inventory)
    monkeypatch.setattr("app.services.recap_video.collector.fetch_week_evidence", scoreboard)

    class Client:
        async def get_players(self):
            return {"p1": {"full_name": "Synthetic Quarterback", "fantasy_positions": ["QB"]}}

        async def get_recap_source(self, path):
            if path.endswith("/state/nfl"):
                data = {"season": "2026", "week": 18, "season_type": "regular"}
            elif path.endswith("/users"):
                data = [{"user_id": f"owner-{i}", "display_name": f"Owner {i}"} for i in range(1, 11)]
            elif path.endswith("/rosters"):
                data = rosters(10)
            elif "bracket" in path:
                data = bracket["winners" if "winners" in path else "losers"]
            elif "matchups" in path:
                data = scores.get(path.rsplit("/", 1)[1], [])
            else:
                data = {"season": "2026", "name": "Synthetic League", "roster_positions": POSITIONS, "settings": settings}
            return {"ok": True, "data": data, "raw": dump(data), "source": path, "provider_timestamp": "x"}
    await seed_job(maker)
    async with maker.begin() as db:
        (await db.get(LeagueSeason, "synthetic")).latest_week = 17

    @asynccontextmanager
    async def fence():
        async with maker.begin() as db:
            yield db
    now = int(datetime(2027, 1, 6, tzinfo=timezone.utc).timestamp())
    assert await collect_recap(Client(), "synthetic", tmp_path, fence, now)
    async with maker() as db:
        saved = [json.loads(o.snapshot_json) for o in (await db.scalars(select(RecapObservation))).all()]
    final = next(s for s in saved if s["period_id"] == "playoff:3")
    assert (final["participant_error"], final["source_errors"]) == ("", [])
    assert {len(final["scores"][w]) for w in ("16", "17")} == {10} and len(final["scores"]["15"]) == 4
    assert next(p for p in final["pairings"] if p["source_id"] == "losers:3")["winner"] == 8
