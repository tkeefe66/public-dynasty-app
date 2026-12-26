"""Cut what is still disputed in a video script, and keep the rest.

The same rule the written recap follows (owner decision 2026-12-25). A script
used to be thrown away whole when one line failed its last review, so a week
with a finished article never got its video.
"""
from __future__ import annotations

import re

from sleeper_dynasty.engine.recap_narration import narration_chunks
from sleeper_dynasty.engine.recap_review_findings import settle_review, swapped_scores
from sleeper_dynasty.engine.recap_video_claims import validate_script
from sleeper_dynasty.llm.recap_disputed import MIN_KEPT, _cut, _matches, _sentences, _words


def _spoken(phrase, text):
    return re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", text, re.I) is not None


def _wrong_record(value, segment, index):
    """A number record that does not say what its claim says."""
    claim = index.get(value["claim_id"], {})
    return (value["claim_id"] not in segment["claim_ids"] or not value["exact"]
            or value["exact"] != claim.get("values", {}).get(value["field"])
            or value["spoken"] != claim.get("spoken_values", {}).get(value["field"]))


def _plain_result(segment, claims, index):
    """One spoken line from the verified result, for a part that lost every line."""
    results = [index[i] for i in segment["claim_ids"] if index.get(i, {}).get("kind") == "result"]
    names = {o["id"]: o["name"] for o in claims.get("owners", [])}
    if len(results) != 1 or results[0].get("winner_id") not in results[0]["owner_ids"]:
        return ""
    ids, spoken = results[0]["owner_ids"], results[0].get("spoken_values", {})
    scores = dict(zip(ids, (spoken.get("score_a"), spoken.get("score_b"))))
    winner = results[0]["winner_id"]
    loser = next((i for i in ids if i != winner), None)
    if not all((names.get(winner), names.get(loser), scores.get(winner), scores.get(loser))):
        return ""
    return f"{names[winner]} beat {names[loser]}, {scores[winner]} to {scores[loser]}."


def finish_script(script, claims, published_article, verdict):
    """Return (script, removed sentences, findings no sentence could be found for).

    Pure and deterministic: the saved script is checked by running this again on
    the two saved answers. Raises ValueError when what is left does not pass the
    app's own checks, still covers too little, or a part would become empty.
    """
    if not verdict["issues"] and not (verdict["approved"] and all(verdict["checks"].values())):
        raise ValueError("The review refused this script without saying why; refusing narration")
    index = {c["id"]: c for c in claims["claims"]}
    parts = {"opening": script["opening"], "closing": script["closing"],
             **{s["id"]: s["text"] for s in script["segments"]}}
    segments = {s["id"]: s for s in script["segments"]}
    chosen = {name: set() for name in parts}
    unplaced = []
    standing, _ = settle_review(script, claims, verdict)
    for issue in standing:
        named = issue.get("segment_id")
        for name in ([named] if named in parts else list(parts)):
            found = _matches(parts[name], _sentences(parts[name]), str(issue.get("quote", "")))
            chosen[name] |= found
            if found:
                break
        else:
            unplaced.append(issue)
    for name, segment in segments.items():
        for value in segment["spoken_numbers"]:
            if _wrong_record(value, segment, index) and value["spoken"].strip():
                chosen[name] |= {span for span in _sentences(parts[name])
                                 if _spoken(value["spoken"], parts[name][span[0]:span[1]])}
    removed, kept = [], {}
    for name, text in parts.items():
        kept[name] = _cut(text, chosen[name]) if chosen[name] else text
        removed += [text[a:b] for a, b in sorted(chosen[name])]
    for name, segment in segments.items():
        if swapped_scores({**segment, "text": kept[name]}, claims):
            spans = _sentences(kept[name])
            clean = next((s for s in spans if not swapped_scores({**segment, "text": _cut(kept[name], [s])}, claims)), None)
            if clean is None:
                raise ValueError("Video script gives a score to the wrong owner; refusing narration")
            removed.append(kept[name][clean[0]:clean[1]])
            kept[name] = _cut(kept[name], [clean])
    for name, segment in segments.items():
        if not _words(kept[name]):
            kept[name] = _plain_result(segment, claims, index)
    if any(not _words(text) for text in kept.values()):
        raise ValueError("Video script would lose a whole part; refusing narration")
    if sum(len(_words(t)) for t in kept.values()) < MIN_KEPT * sum(len(_words(t)) for t in parts.values()):
        raise ValueError("Video script has too little left without its disputed lines; refusing narration")
    result = {**script, "opening": kept["opening"], "closing": kept["closing"], "segments": [
        {**s, "text": kept[s["id"]], "spoken_numbers": [
            v for v in s["spoken_numbers"] if not _wrong_record(v, s, index) and _spoken(v["spoken"], kept[s["id"]])]}
        for s in script["segments"]]}
    errors = validate_script(result, claims, published_article)
    if errors:
        raise ValueError("Video script failed its own check: " + ", ".join(errors[:5]))
    narration_chunks(result)
    return result, removed, unplaced
