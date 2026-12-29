"""A finished script is never refused for how it names a game."""
import copy

import pytest

from app.services.recap_video.spoken_anchors import media_script

CLAIMS = {"owners": [{"id": x, "name": n} for x, n in (("a", "Alpha One"), ("b", "bravo22"), ("c", "Charlie"),
                                                       ("d", "Delta"), ("e", "Echo"))],
    "claims": [
        {"id": "r1", "kind": "result", "owner_ids": ["a", "b"], "matchup_ids": ["m1"], "winner_id": "b", "result": "win",
         "spoken_values": {"score_a": "ninety", "score_b": "one hundred one"}},
        {"id": "r2", "kind": "result", "owner_ids": ["c", "d"], "matchup_ids": ["m2"], "winner_id": "c", "result": "win",
         "spoken_values": {"score_a": "eighty point five", "score_b": "seventy"}},
        {"id": "s", "kind": "owner_status", "owner_ids": ["e"], "matchup_ids": [], "status": "bye"},
        {"id": "p", "kind": "player", "owner_ids": ["a"], "matchup_ids": ["m1"]}]}


def part(ident, claim_ids, text, numbers=()):
    return {"id": ident, "owner_ids": [], "matchup_ids": [], "claim_ids": claim_ids, "text": text,
            "spoken_numbers": list(numbers)}


def payload(*parts):
    return {"claims": CLAIMS, "script": {"opening": "Hi.", "closing": "Bye.", "segments": list(parts), "premises": []}}


def plan(script):
    from media.timeline import scene_plan
    return [a["claim"]["id"] for group in scene_plan(script, CLAIMS).values() for a in group]


def test_a_script_the_worker_accepts_is_not_touched():
    saved = payload(part("x", ["r1"], "bravo22 beat Alpha One."), part("y", ["s"], "Echo had a bye."))
    assert media_script(saved) is saved["script"]


@pytest.mark.parametrize("text", ["Alpha One's defense vanished.", "bravo22 cruised past Alpha One.", "What a game."])
def test_a_part_that_does_not_name_its_result_says_it_first(text):
    # Mutation: refuse the script, which is what stopped every paid script before narration.
    script = media_script(payload(part("x", ["r1"], text)))
    assert script["segments"][0]["text"] == "bravo22 beat Alpha One. " + text
    assert plan(script) == ["r1"]


def test_two_games_told_together_each_get_their_own_score():
    # Mutation: keep one part for both and the worker cannot time the scores.
    number = {"claim_id": "r2", "field": "score_a", "exact": "80.5", "spoken": "eighty point five"}
    saved = payload(part("x", ["r1", "r2"], "Alpha One and Charlie split. Charlie smiled at eighty point five.", [number]))
    before = copy.deepcopy(saved)
    script = media_script(saved)
    assert [s["text"] for s in script["segments"]] == [
        "bravo22 beat Alpha One. Alpha One and Charlie split. Charlie smiled at eighty point five.",
        "Charlie beat Delta, eighty point five to seventy."]
    assert plan(script) == ["r1", "r2"] and saved == before
    assert media_script({**saved, "script": script}) is script


def test_commentary_and_a_bye_are_spoken_without_a_score_of_their_own():
    script = media_script(payload(part("w", ["p"], "Big week."), part("x", ["r1"], "bravo22 beat Alpha One."),
                                  part("y", ["p"], "The bench was better."), part("z", ["s"], "Echo rested.")))
    assert script["opening"] == "Hi. Big week."
    assert [s["text"] for s in script["segments"]] == [
        "bravo22 beat Alpha One. The bench was better.", "Echo had a bye. Echo rested."]
    assert plan(script) == ["r1", "s"]


@pytest.mark.parametrize("status,line", [("season_finished", "Echo finished the season earlier."),
    ("not_scheduled", "Echo finished the week without a final result."),
    ("other_schedule", "Echo finished the week without a final result.")])
def test_every_status_the_app_knows_can_be_spoken(status, line):
    claims = copy.deepcopy(CLAIMS)
    claims["claims"][2]["status"] = status
    script = media_script({**payload(part("z", ["s"], "Quiet week.")), "claims": claims})
    assert script["segments"][0]["text"] == line + " Quiet week."


@pytest.mark.parametrize("text", ["bravo22 beat Alpha One and one hundred one point five to ninety was plenty.",
    "bravo22 cruised past Alpha One with one hundred one point five to ninety."])
def test_a_number_heard_only_inside_another_does_not_stop_the_script(text):
    # Mutation: refuse the script, as week 5 was on 2026-12-29 (numeric_anchor_ambiguous).
    notes = [{"claim_id": "r1", "field": "score_b", "exact": "101", "spoken": "one hundred one"},
             {"claim_id": "r1", "field": "score_a", "exact": "90", "spoken": "ninety"}]
    script = media_script(payload(part("x", ["r1"], text, notes)))
    assert script["segments"][0]["text"].endswith(text)
    assert script["segments"][0]["spoken_numbers"] == notes[1:]
    assert plan(script) == ["r1"]
