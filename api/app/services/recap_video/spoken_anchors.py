"""Make every part of an approved script name the game it is about.

The render worker shows a score when the narration names both owners and says
who won. It refuses a script whose words do not do that, and it runs from a
pinned image, so that rule cannot be relaxed from here. The writer is judged on
facts, not on that wording, so finished scripts were refused after they were
paid for. Here the app adds one plain sentence built from the verified result
to a part the worker would refuse. A script that already passes is unchanged.

Pure: the same saved script always gives the same narration.
"""


def _line(claim, names, *, score=False):
    owners = [names[o] for o in claim["owner_ids"]]
    if claim["kind"] == "owner_status":
        return owners[0] + {"bye": " had a bye.", "season_finished": " finished the season earlier."}.get(
            claim["status"], " finished the week without a final result.")
    if claim.get("winner_id") is None:
        return f"{owners[0]} tied {owners[1]}."
    index = claim["owner_ids"].index(claim["winner_id"])
    spoken = claim["spoken_values"]
    points = [spoken["score_a"], spoken["score_b"]]
    return f"{owners[index]} beat {owners[1 - index]}" + (f", {points[index]} to {points[1 - index]}." if score else ".")


def _audible(segment):
    """Leave out a number note whose words are heard only inside another number.

    "one hundred" inside "one hundred fifty" is in the text but is never spoken
    as itself, so nothing can be timed by it. The text is not changed, and the
    finished recording is still compared with every word of it.
    """
    from app.services.recap_video.audio import _tokens
    tokens = _tokens(segment["text"])

    def heard(note):
        said = _tokens(note["spoken"])
        return any(tokens[i:i + len(said)] == said for i in range(len(tokens) - len(said) + 1))
    return {**segment, "spoken_numbers": [n for n in segment["spoken_numbers"] if heard(n)]}


def media_script(payload):
    try:
        return _anchored(payload)
    except (KeyError, TypeError):
        return payload["script"]  # Mismatched records: the plan refuses these by name.


def _anchored(payload):
    from media.timeline import scene_plan
    script, claims = payload["script"], payload["claims"]

    def passes(segments):
        try:
            scene_plan({"segments": segments}, claims)
            return True
        except ValueError:
            return False

    if passes(script["segments"]):
        return script
    script = {**script, "segments": [_audible(s) for s in script["segments"]]}
    if passes(script["segments"]):
        return script
    index = {c["id"]: c for c in claims["claims"]}
    names = {o["id"]: o["name"] for o in claims["owners"]}

    def shown(segment):
        return [index[i] for i in segment["claim_ids"] if index[i]["kind"] in ("result", "owner_status")]

    # Commentary with no game of its own is spoken with the part before it.
    opening, parts = script["opening"], []
    for segment in script["segments"]:
        if shown(segment):
            parts.append(segment)
        elif parts:
            last = parts[-1]
            parts[-1] = {**last, "text": last["text"] + " " + segment["text"],
                "claim_ids": list(dict.fromkeys([*last["claim_ids"], *segment["claim_ids"]])),
                "spoken_numbers": last["spoken_numbers"] + segment["spoken_numbers"]}
        else:
            opening += " " + segment["text"]
    segments = []
    for segment in parts:
        if passes([segment]):
            segments.append(segment)
            continue
        first, *others = shown(segment)
        moved = {c["id"] for c in others}
        segments.append({**segment, "text": _line(first, names) + " " + segment["text"],
            "claim_ids": [i for i in segment["claim_ids"] if i not in moved],
            "matchup_ids": first["matchup_ids"], "owner_ids": first["owner_ids"],
            "spoken_numbers": [n for n in segment["spoken_numbers"] if n["claim_id"] not in moved]})
        # The worker cannot tell two games apart in one part, so every other
        # game it covered gets its own result line and its own score.
        for claim in others:
            segments.append({"id": segment["id"] + ":" + claim["id"], "owner_ids": claim["owner_ids"],
                "matchup_ids": claim["matchup_ids"], "claim_ids": [claim["id"]],
                "text": _line(claim, names, score=True), "spoken_numbers": []})
    return {**script, "opening": opening, "segments": segments}
