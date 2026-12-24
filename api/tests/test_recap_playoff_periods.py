"""Playoff weeks that production could not read on 2026-12-15, by league shape."""
import copy

import pytest

from app.services.recap_video.periods import build_participants, scoring_period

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
    period.update(roster_positions=POSITIONS, playoff_type=settings["playoff_type"])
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


def test_brackets_on_different_weeks_keep_the_title_games():
    # Mutation: refuse the league whenever the brackets have different lengths.
    bracket, settings = two_week_final()
    scores = {"15": week(10, {1: {9: "158.2", 5: "148.6"}, 2: {2: "136.2", 3: "98.8"}, 3: {10: "129.6", 1: "117.7"},
                              4: {8: "127.6", 7: "133.1"}, 5: {4: "136.1", 6: "140.3"}})}
    period, result = built(10, scores, bracket, settings, 15)
    assert period["nfl_weeks"] == [15]
    assert result["participant_error"] == ""
    assert {frozenset(p["rosters"]) for p in result["pairings"]} == {frozenset(s) for s in ((9, 5), (2, 3), (10, 1))}
    assert {p["roster_id"] for p in result["participants"] if p["status"] == "other_schedule"} == {4, 6, 7, 8}

    final = {"16": week(10, {1: {9: "100.1", 2: "90.1"}, 2: {5: "88.5", 3: "70.1"}, 4: {8: "10.1", 7: "11.1"}, 5: {4: "12.1", 6: "13.1"}}),
             "17": week(10, {1: {9: "100.1", 2: "90.1"}, 2: {5: "88.5", 3: "70.1"}})}
    for number in (16, 17):
        period, result = built(10, final, bracket, settings, number)
        assert (period["period_id"], period["nfl_weeks"], result["participant_error"]) == ("playoff:3", [16, 17], "")
        assert len(result["pairings"]) == 2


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
