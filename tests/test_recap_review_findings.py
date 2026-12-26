"""Rows and narration from the six held production scripts; owner names changed."""
from copy import deepcopy

import pytest

from sleeper_dynasty.engine.recap_review_findings import review_accepts, score_pairing, settle_review
from sleeper_dynasty.engine.recap_video_claims import compile_claims, spoken_decimal, validate_script
from sleeper_dynasty.llm.recap_video_writer import RecapVideoWriter, ScriptHold
from tests.test_recap_video_claims import script_for, snapshot
from tests.test_recap_video_writer import Client, review

OWNERS = {"a": "Ann", "b": "Bob", "c": "cy"}


def result(first, score_a, second, score_b):
    values = {"score_a": score_a, "score_b": score_b}
    return {"id": "result:1", "kind": "result", "owner_ids": [first, second], "values": values,
            "spoken_values": {k: spoken_decimal(v) for k, v in values.items()},
            "winner_id": first if float(score_a) > float(score_b) else second}


@pytest.mark.parametrize("text,state", [
    ("Bob beats Ann, one hundred fifteen point four to eighty point six four", "proven"),
    ("Bob obliterates Ann. One hundred fifteen point four to eighty point six four.", "proven"),
    ("Matchup 1. Ann eighty point six four, Bob one hundred fifteen point four.", "proven"),
    ("Bob put up one hundred fifteen point four. Ann put up eighty point six four.", "proven"),
    ("Ann falls to Bob, one hundred fifteen point four to eighty point six four.", "proven"),
    # Real swaps, each a different way round.
    ("Bob beats Ann, eighty point six four to one hundred fifteen point four", "contradicted"),
    ("Ann beats Bob, one hundred fifteen point four to eighty point six four", "contradicted"),
    ("Ann one hundred fifteen point four, Bob eighty point six four.", "contradicted"),
    ("Bob wins. Ann put up one hundred fifteen point four.", "contradicted"),
    # Not read, so neither cleared nor accused.
    ("Bob embarrasses Ann, one hundred fifteen point four to eighty point six four", "unknown"),
    ("If Ann beats Bob next time I will eat this microphone.", "unknown"),
    ("Ann had one hundred fifteen point four hung on her.", "unknown"),
    ("Ann put up one hundred fifteen point four six in September.", "unknown"),
])
def test_scoreline_owner_is_read_from_the_sentence(text, state):
    # Mutation: read score_a as the first score spoken, or accept a reversed scoreline.
    assert score_pairing(text, result("a", "80.64", "b", "115.40"), OWNERS)[0] == state


def scripted(text=None):
    """The synthetic league, matchup 1 narrated winner first by its real names."""
    source = snapshot()
    source["scores"]["4"][1]["points"] = "115.40"
    source["pairings"][0]["winner"] = 2
    claims = compile_claims(source)
    script = script_for(claims)
    segment = script["segments"][0]
    a, b = (next(o["name"] for o in claims["owners"] if o["id"] == i) for i in segment["owner_ids"])
    values = next(c for c in claims["claims"] if c["id"] == segment["claim_ids"][0])["spoken_values"]
    segment["text"] = (text or "{b} beats {a}, {sb} to {sa}.").format(
        a=a, b=b, sa=values["score_a"], sb=values["score_b"])
    return claims, script


def order_complaint(script):
    segment = script["segments"][0]
    return {"code": "SCORE_OWNER_SWAP", "segment_id": segment["id"], "quote": segment["text"].rstrip("."),
            "evidence": "result:1 defines score_a as the first owner and score_b as the second. The script "
                        "narrates the second owner's score first, reversing the source owner order."}


ARTICLE = {"digest": "published-revision-2", "markdown": "Roast"}


def test_a_false_order_complaint_needs_no_repair():
    # Mutation: treat every reviewer row as a finding; four paid calls then hold the script.
    claims, script = scripted()
    verdict = {**review(script, [order_complaint(script)]), "approved": False}
    verdict["checks"]["spoken_numbers"] = False
    client = Client([script, verdict])
    assert RecapVideoWriter(client=client).write(claims, ARTICLE)["reviews"] == [verdict]
    assert len(client.requests) == 2


def test_a_real_swap_is_never_narrated_even_when_the_reviewer_approves_it():
    # Mutation: leave swaps to the reviewer.
    claims, script = scripted("{b} beats {a}, {sa} to {sb}.")
    assert validate_script(script, claims, ARTICLE) == ["score_owner_swap:" + script["segments"][0]["id"]]
    client = Client([script, review(script), script, review(script)])
    result = RecapVideoWriter(client=client).write(claims, ARTICLE)
    assert validate_script(result, claims, ARTICLE) == []
    assert result["segments"][0]["text"] != script["segments"][0]["text"]
    assert "score_owner_swap" in client.requests[2]["messages"][0]["content"]
    # And the same complaint is not cleared when it is true.
    verdict = review(script, [order_complaint(script)])
    assert settle_review(script, claims, verdict)[0] == verdict["issues"]


@pytest.mark.parametrize("ending", [
    "That is 8 starters at or above 10 points. Claim is correct \u2014 removing this issue.",
    "Article agrees. No error \u2014 withdraw.",
    "Both are correctly labelled. No field mismatch exists \u2014 removing this issue.",
    "10.00 is double digits. Script is consistent. No error.",
    "Values are correctly attributed. No error here \u2014 removing this entry."])
def test_a_row_the_reviewer_withdrew_is_not_a_finding(ending):
    # Mutation: send withdrawn rows to the repair, which then changes correct lines.
    claims, script = scripted()
    verdict = review(script, [{"code": "FACTS_UNSUPPORTED", "segment_id": script["segments"][0]["id"],
                               "quote": "eight starters in double digits", "evidence": ending}])
    assert settle_review(script, claims, verdict) == ([], verdict["issues"])


@pytest.mark.parametrize("evidence", [
    # The real defect of each held script must still stand.
    "The claim that he has 'the worst ceiling among all ten teams' is FALSE \u2014 15.50 is lower than 17.78.",
    "The correct count is four rosters. This is a factual error.",
    "It is factually inaccurate per the data. This is an UNRESOLVED ERROR.",
    "The mapping is correct, so this is not an error in the table, but the attribution error remains unresolved.",
    "This player started for the other owner. The line should be withdrawn.",
    "Name the right owner to remove this issue",
    "The script says there was no error; three starters is wrong."])
def test_a_standing_finding_is_never_settled(evidence):
    # Mutation: match "error"/"withdraw" anywhere in the reviewer's text.
    claims, script = scripted()
    verdict = review(script, [{"code": "FACT", "segment_id": script["segments"][0]["id"],
                               "quote": "some line", "evidence": evidence}])
    assert settle_review(script, claims, verdict) == (verdict["issues"], [])
    assert not review_accepts(script, claims, verdict)


def test_a_refusal_with_no_reason_is_not_an_approval():
    claims, script = scripted()
    assert not review_accepts(script, claims, {**review(script), "approved": False})


def test_only_standing_rows_reach_the_repair():
    # Mutation: hand the repair the settled rows as well.
    claims, script = scripted()
    real = {"code": "FACT", "segment_id": script["segments"][1]["id"], "quote": "x", "evidence": "This is false."}
    verdict = review(script, [order_complaint(script), real])
    client = Client([script, verdict, script, review(script)])
    RecapVideoWriter(client=client).write(claims, ARTICLE)
    import json
    assert json.loads(client.requests[2]["messages"][0]["content"])["issues"] == [real]


def test_computed_tables_answer_the_miscounted_lines_and_old_jobs_replay_unchanged():
    # Mutation: count a team's starters instead of teams, rank ceilings the
    # wrong way up, or change the request of a job that already paid for a call.
    from sleeper_dynasty.llm.recap_video_tables import video_tables
    source = snapshot()
    for index, best in enumerate(("38.5", "17.78", "15.5", "36")):
        row = source["scores"]["4"][index]
        row["players_points"] = {**row["players_points"], "a": best, "b": "2", "c": "1", "d": "0"}
        row["points"] = str(sum(__import__("decimal").Decimal(row["players_points"][p]) for p in "abcd"))
    for index, pair in enumerate(source["pairings"][:2]):
        first, second = (source["scores"]["4"][r - 1] for r in pair["rosters"])
        pair["winner"] = pair["rosters"][0 if float(first["points"]) > float(second["points"]) else 1]
    claims = compile_claims(source)
    week = video_tables(claims)["starters_by_nfl_week"]["4"]
    assert week["teams_with_a_starter_at_or_above"]["35"] == 2
    teams = {t["team"]: t for t in week["teams"]}
    # The league minimum is 10.001 elsewhere, so 17.78 is not the lowest ceiling.
    assert teams["Owner 2"]["best_starter_rank_among_team_bests_lowest_first"] == 10
    assert teams["Owner 1"]["starters_below"]["10"] == 3
    script = script_for(claims)
    old, new = Client([script, review(script)]), Client([script, review(script)])
    RecapVideoWriter(client=old).write(deepcopy(claims), ARTICLE)
    RecapVideoWriter(client=new, evidence_version=2).write(deepcopy(claims), ARTICLE)
    assert all("score_tables" not in str(r) for r in old.requests)
    assert all("score_tables" in r["messages"][0]["content"] and "Never count" in r["system"] for r in new.requests)
