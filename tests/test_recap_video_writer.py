from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from tests.test_recap_video_claims import snapshot, script_for


class Client:
    def __init__(self, outputs):
        self.outputs, self.requests, self.messages = iter(outputs), [], self

    def create(self, **request):
        self.requests.append(request)
        return SimpleNamespace(stop_reason="tool_use", content=[SimpleNamespace(type="tool_use",
            name=request["tools"][0]["name"], input=next(self.outputs))])


def review(script, issues=None):
    return {"approved": not issues, "issues": issues or [],
            "checked_segment_ids": ["opening", *[s["id"] for s in script["segments"]], "closing"],
            "checks": {k: True for k in ("facts", "article_agreement", "coverage", "spoken_numbers", "premise_variety")}}


def test_bounded_repair_review_order_and_no_fifth_call():
    # Mutation: return repaired script before fresh review or silently attempt a fifth paid call.
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    from sleeper_dynasty.llm.recap_video_writer import RecapVideoWriter
    claims = compile_claims(snapshot())
    script = script_for(claims)
    issue = {"code": "unsupported_personal", "segment_id": script["segments"][0]["id"],
             "quote": "invented anecdote", "evidence": "No source supports this anecdote"}
    client = Client([script, review(script, [issue]), script, review(script, [issue])])
    # No sentence says this, so there is nothing to cut.
    result = RecapVideoWriter(client=client).write(claims, {"digest": "published-revision-2", "markdown": "Published roast"})
    assert result["segments"] == script["segments"]
    assert [r["tools"][0]["name"] for r in client.requests] == ["submit_script", "review_script", "submit_script", "review_script"]


def test_review_covers_every_segment_and_saved_article_context():
    # Mutation: approve from boolean alone; omit complete published article from reviewer.
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    from sleeper_dynasty.llm.recap_video_writer import RecapVideoWriter, ScriptHold
    claims = compile_claims(snapshot())
    script = script_for(claims)
    verdict = review(script)
    verdict["checked_segment_ids"].pop()
    client = Client([script, verdict])
    with pytest.raises(ScriptHold, match="review_incomplete"):
        RecapVideoWriter(client=client).write(claims, {"digest": "published-revision-2", "markdown": "Corrected published roast"})
    assert "Corrected published roast" in client.requests[1]["messages"][0]["content"]


def test_a_review_that_names_something_extra_still_covers_the_script():
    # Mutation: throw away two paid reviews because the list also said "premises".
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    from sleeper_dynasty.llm.recap_video_writer import RecapVideoWriter
    claims = compile_claims(snapshot())
    script = script_for(claims)
    verdict = review(script)
    verdict["checked_segment_ids"].append("premises")
    done = RecapVideoWriter(client=Client([script, verdict])).write(claims, {"digest": "published-revision-2", "markdown": "Roast"})
    assert done["reviews"][-1]["checked_segment_ids"][-1] == "premises"


def test_approved_complete_script_retains_numbers_and_prompt_contract():
    # Mutation: hard truncate longer scripts or inject raw multi-megabyte snapshots into prompts.
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    from sleeper_dynasty.llm.recap_video_writer import RecapVideoWriter
    claims = compile_claims(snapshot())
    script = script_for(claims)
    script["segments"][0]["text"] = "What a damned football league. " * 60
    client = Client([script, review(script)])
    result = RecapVideoWriter(client=client).write(claims, {"digest": "published-revision-2", "markdown": "Roast"})
    assert result["segments"][0]["text"] == script["segments"][0]["text"]
    prompt = client.requests[0]["system"]
    assert all(term in prompt for term in ("Cal Mercer", "AM-radio", "profanity", "callback", "not a hard"))


@pytest.mark.parametrize('max_calls', [2, 4])
def test_oversized_complete_script_uses_only_existing_repair_allowance(max_calls):
    # Mutation: truncate missing owners, ignore the paid envelope, or buy an extra repair.
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    from sleeper_dynasty.llm.recap_video_writer import RecapVideoWriter, ScriptHold
    claims = compile_claims(snapshot())
    script = script_for(claims)
    oversized = deepcopy(script)
    oversized['segments'][0]['text'] = 'What a damned football league. ' * 1000
    client = Client([oversized, review(oversized), script, review(script)])
    writer = RecapVideoWriter(client=client, max_calls=max_calls)
    if max_calls == 2:
        with pytest.raises(ScriptHold, match='narration_segment_exceeds_envelope'):
            writer.write(claims, {'digest': 'published-revision-2'})
    else:
        result = writer.write(claims, {'digest': 'published-revision-2'})
        assert result['segments'] == script['segments']
    assert len(client.requests) == max_calls


@pytest.mark.parametrize("code", ["article_disagreement", "unsupported_injury", "invented_anecdote", "meaningless_owner_coverage"])
def test_semantic_review_issues_remove_the_line_even_with_complete_ids(code):
    # Mutation: ignore review issues because deterministic ID coverage passes.
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    from sleeper_dynasty.llm.recap_video_writer import RecapVideoWriter
    claims = compile_claims(snapshot())
    script = script_for(claims)
    verdict = review(script, [{"code": code, "segment_id": script["segments"][0]["id"],
        "quote": "Football has consequences.", "evidence": "Overlapping facts contradict corrected article or lack source."}])
    client = Client([script, verdict])
    result = RecapVideoWriter(client=client, max_calls=2).write(claims, {"digest": "published-revision-2", "markdown": "Correction"})
    assert "consequences" not in result["segments"][0]["text"]
    assert len(client.requests) == 2


def test_recycled_premise_is_sent_to_the_repair():
    # Mutation: trust approval boolean despite an exact repeated premise without explanation.
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    from sleeper_dynasty.llm.recap_video_writer import RecapVideoWriter
    claims = compile_claims(snapshot())
    script = script_for(claims)
    script["premises"] = [{"premise": "The score is a parking ticket", "punchline": "Pay up", "owner_ids": ["owner-1"]}]
    history = [{"episode_id": "last", "premises": script["premises"]}]
    client = Client([script, review(script), script, review(script)])
    RecapVideoWriter(client=client).write(claims, {"digest": "published-revision-2"}, recent_premises=history)
    # The repair is told. A joke told twice does not cost the week its video.
    assert "repeated_premise" in client.requests[2]["messages"][0]["content"]


def test_successful_repair_requires_final_review_and_stops_at_four():
    # Mutation: skip final review or use draft model for repair outside immutable stage plan.
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    from sleeper_dynasty.llm.recap_video_writer import RecapVideoWriter
    claims = compile_claims(snapshot())
    script = script_for(claims)
    bad = deepcopy(script)
    bad["segments"].pop()
    client = Client([bad, review(bad), script, review(script)])
    result = RecapVideoWriter(client=client, model="draft", review_model="review").write(claims, {"digest": "published-revision-2"})
    assert result["segments"] == script["segments"]
    assert [r["model"] for r in client.requests] == ["draft", "review", "review", "review"]
    assert len(result["reviews"]) == 2


def test_score_reference_repair_receives_actual_field_and_expected_values():
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    from sleeper_dynasty.llm.recap_video_writer import RecapVideoWriter
    claims = compile_claims(snapshot())
    script = script_for(claims)
    bad = deepcopy(script)
    segment = bad['segments'][0]
    segment['text'] = 'forty point zero zero three points.'
    segment['spoken_numbers'] = [{'claim_id': segment['id'], 'field': 'score_a',
        'exact': '40.003', 'spoken': 'forty point zero zero three'}]
    client = Client([bad, review(bad), script, review(script)])
    RecapVideoWriter(client=client).write(claims, {'digest': 'published-revision-2'})
    for request_index, key in [(1, 'deterministic_issues'), (2, 'issues')]:
        issues = json.loads(client.requests[request_index]['messages'][0]['content'])[key]
        issue = next(i for i in issues if i['code'].startswith('spoken_number:'))
        assert issue['segment_id'] == segment['id']
        assert issue['quote'] == 'forty point zero zero three'
        assert all(part in issue['evidence'] for part in ('score_a', '40.003', '40.004', 'forty point zero zero four'))


def finish(script, claims, issues, **verdict):
    from sleeper_dynasty.llm.recap_video_disputed import finish_script
    return finish_script(script, claims, {"digest": "published-revision-2"}, {**review(script, issues), **verdict})


def disputed(script, quote, index=0):
    return {"code": "FACT", "segment_id": script["segments"][index]["id"], "quote": quote, "evidence": "Not in the evidence."}


def test_a_line_still_disputed_after_the_last_review_is_cut_and_the_video_goes_on():
    # Mutation: hold the whole script, which left the video league without one video in 15 weeks.
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    from sleeper_dynasty.llm.recap_video_writer import RecapVideoWriter
    claims = compile_claims(snapshot())
    script = script_for(claims)
    script["segments"][0]["text"] = "Football has consequences. Owner 1 has never lost to anyone. That is all."
    issue = disputed(script, "Owner 1 has never lost to anyone")
    client = Client([script, review(script, [issue]), script, review(script, [issue])])
    result = RecapVideoWriter(client=client).write(claims, {"digest": "published-revision-2"})
    assert result["segments"][0]["text"] == "Football has consequences. That is all."
    assert result["segments"][1:] == script["segments"][1:] and len(client.requests) == 4


def test_a_part_that_loses_every_line_gets_the_verified_score():
    # Mutation: drop the segment and two owners disappear from the show.
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    claims = compile_claims(snapshot())
    script = script_for(claims)
    result, removed, unplaced = finish(script, claims, [disputed(script, "Football has consequences.")])
    assert result["segments"][0]["text"] == (
        "Owner 1 beat Owner 2, forty point zero zero four to forty point zero zero three.")
    assert removed == ["Football has consequences."] and unplaced == []


def test_a_number_read_from_the_wrong_record_leaves_with_its_sentence():
    # Mutation: keep the sentence and drop only the record, and a wrong score is narrated.
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    claims = compile_claims(snapshot())
    script = script_for(claims)
    segment = script["segments"][0]
    segment["text"] = "A quiet week. Owner 1 put up ninety points."
    segment["spoken_numbers"] = [{"claim_id": segment["id"], "field": "score_a", "exact": "90", "spoken": "ninety"}]
    result, _, _ = finish(script, claims, [])
    assert (result["segments"][0]["text"], result["segments"][0]["spoken_numbers"]) == ("A quiet week.", [])


def test_a_script_nothing_is_wrong_with_is_returned_unchanged():
    # The save step compares this result with the saved script.
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    claims = compile_claims(snapshot())
    script = script_for(claims)
    script["opening"] += "\n\n\nTwo  spaces. "
    assert finish(script, claims, []) == (script, [], [])


@pytest.mark.parametrize("change", ["unexplained", "opening", "too_little"])
def test_a_script_that_cannot_be_saved_is_still_refused(change):
    from sleeper_dynasty.engine.recap_video_claims import compile_claims
    claims = compile_claims(snapshot())
    script = script_for(claims)
    issues, verdict = [], {}
    if change == "unexplained":
        verdict = {"approved": False}
    elif change == "opening":
        issues = [{**disputed(script, script["opening"]), "segment_id": "opening"}]
    else:
        script["closing"] = "Bye. " + "This is an invented story about nobody in particular. " * 40
        issues = [{**disputed(script, "This is an invented story about nobody in particular."), "segment_id": "closing"}]
    with pytest.raises(ValueError):
        finish(script, claims, issues, **verdict)
