"""The figures the Weekly Analyst reviewers kept getting wrong, computed once."""
from sleeper_dynasty.llm.recap_score_tables import score_tables


def _matchups(pairs):
    return [{"winner": w, "loser": l, "winner_points": wp, "loser_points": lp,
             "margin": round(wp - lp, 2), "tied": False, "blowout": wp - lp >= 30, "nailbiter": wp - lp <= 5}
            for (w, wp), (l, lp) in pairs]


# Week 12 as logged on 2026-12-01: three reviews called Parker's figure 7, 8, then 9.
WEEK_12 = _matchups([
    (("tom", 213.94), ("Joey", 81.04)), (("Cormac", 168.24), ("Parker", 162.34)),
    (("Drama", 154.14), ("Bobby", 148.32)), (("Mikey", 150.42), ("Oliver", 139.72)),
    (("Keegan", 134.5), ("Smitty", 132.4)), (("Amir", 108.12), ("Ago", 107.0))])


def _team(tables, name):
    return next(t for t in tables["team_scores_highest_first"] if t["team"] == name)


def test_team_ranks_and_outscored_counts_are_settled_by_arithmetic():
    tables = score_tables({"matchups": WEEK_12})
    parker, bobby = _team(tables, "Parker"), _team(tables, "Bobby")
    assert (parker["other_teams_outscored"], parker["other_teams_total"]) == (9, 11)
    assert (parker["rank_highest_first"], parker["result"]) == (3, "loss")
    assert bobby["other_teams_outscored"] == 6
    assert [t["team"] for t in tables["team_scores_highest_first"]][:2] == ["tom", "Cormac"]
    assert _team(tables, "Joey")["rank_lowest_first"] == 1
    assert tables["team_count"] == 12


def test_would_have_won_counts_compare_against_each_other_matchups_top_score():
    tables = score_tables({"matchups": WEEK_12})
    # Parker's 162.34 beats the top score of four other games (154.14, 150.42,
    # 134.5, 108.12) and loses to tom's 213.94; his own game is not counted.
    parker = _team(tables, "Parker")
    assert (parker["other_matchups_whose_top_score_it_beats"], parker["other_matchups_total"]) == (4, 5)
    assert _team(tables, "Ago")["other_matchups_whose_top_score_it_beats"] == 0


def test_margins_rank_largest_and_closest():
    tables = score_tables({"matchups": WEEK_12})
    margins = tables["matchup_margins_largest_first"]
    assert (margins[0]["winner"], margins[0]["rank_largest_first"]) == ("tom", 1)
    assert next(m for m in margins if m["winner"] == "Amir")["rank_closest_first"] == 1
    assert (tables["blowouts"], tables["nailbiters"]) == (1, 2)


def test_starter_counts_thresholds_zeros_and_league_leaders():
    packet = {"matchups": [], "source_snapshot": {
        "participants": [{"roster_id": 1, "owner_name": "Drama"}, {"roster_id": 2, "owner_name": "John"}],
        "scores": {"10": [
            {"roster_id": 1, "starters": ["a", "b", "c", "0"],
             "players_points": {"a": "20.3", "b": "20.2", "c": "19.4"}},
            {"roster_id": 2, "starters": ["d", "e"], "players_points": {"d": "45.42", "e": 0}}]}}}
    week = score_tables(packet)["starters_by_nfl_week"]["10"]
    drama = next(t for t in week["teams"] if t["team"] == "Drama")
    # Logged rejection: "three starters at 20-plus — a 20.3, a 20.2, and a 19.4".
    assert drama["starters_at_or_above"]["20"] == 2
    assert drama["starter_points_highest_first"] == ["20.3", "20.2", "19.4", "0"]
    assert (drama["starters_at_zero"], drama["top_starter_rank_in_league"]) == (1, 2)
    assert week["highest_individual_starters"][0] == {"rank": 1, "team": "John", "player_id": "d", "points": "45.42"}


def test_ties_share_a_rank_and_bad_scores_yield_no_table_rather_than_a_guess():
    tied = score_tables({"matchups": _matchups([(("A", 100.0), ("B", 90.0)), (("C", 100.0), ("D", 80.0))])})
    assert _team(tied, "A")["rank_highest_first"] == _team(tied, "C")["rank_highest_first"] == 1
    assert _team(tied, "B")["rank_highest_first"] == 3
    broken = score_tables({"matchups": [{"winner": "A", "loser": "B", "winner_points": None,
                                        "loser_points": 1, "margin": 1}]})
    assert broken["team_scores_highest_first"] == [] and broken["team_count"] == 0
    assert score_tables({"matchups": [], "source_snapshot": {"scores": {"1": [
        {"roster_id": 1, "starters": ["a"], "players_points": {}}]}}})["starters_by_nfl_week"] == {}


def test_older_saved_versions_keep_their_exact_prompt_and_evidence():
    """Paid requests replay under their own version; v6 must not leak into them."""
    from sleeper_dynasty.llm import recap_writer
    packet = {"bench_regret": [], "player_context": {}, "matchups": WEEK_12}
    old = recap_writer._claim_evidence(packet, "recap-owner-evidence-v5")
    assert "score_tables" not in old
    assert "score_tables" in recap_writer._claim_evidence(packet, "recap-owner-evidence-v6")
    v5 = recap_writer.RecapWriter(grounding_version="recap-owner-evidence-v5")._grounding_prompt
    v6 = recap_writer.RecapWriter(grounding_version="recap-owner-evidence-v6")._grounding_prompt
    assert recap_writer.COUNTING_GUIDANCE not in v5 and v5.endswith(recap_writer.EDITORIAL_GUIDANCE)
    assert v6 == v5.replace("recap-owner-evidence-v5", "recap-owner-evidence-v6", 1) + recap_writer.COUNTING_GUIDANCE
    v7 = recap_writer.RecapWriter()._grounding_prompt
    assert v7 == v6.replace("recap-owner-evidence-v6", "recap-owner-evidence-v7", 1) + recap_writer.COMPARISON_GUIDANCE


def test_counts_below_a_score_exist_only_for_new_requests():
    # Mutation: add the new column for every version and break replay of saved requests.
    packet = {"matchups": [], "source_snapshot": {
        "participants": [{"roster_id": 1, "owner_name": "Drama"}],
        "scores": {"5": [{"roster_id": 1, "starters": ["a", "b", "c", "0"],
                          "players_points": {"a": "4.9", "b": "5", "c": "10.1"}}]}}}
    team = score_tables(packet, below=True)["starters_by_nfl_week"]["5"]["teams"][0]
    assert team["starters_below"] == {"5": 2, "10": 3, "15": 4, "20": 4}
    assert "starters_below" not in score_tables(packet)["starters_by_nfl_week"]["5"]["teams"][0]
