"""Settle a misheard name without a person listening.

The speech check writes down what it heard and compares it with the script, word
for word. Team and owner names are often heard with another spelling, and any
difference used to wait for an administrator to listen and approve. Here the app
settles only differences that cannot change a fact: a number, a result word, a
negation or another owner's name is never corrected.

The correction uses the listening-review format, because the render worker runs
from a pinned image that knows no other. The app's own records call it automatic.
Pure: no database and no provider.
"""
import re
from difflib import SequenceMatcher

from app.services.recap_video.audio import _tokens, script_segments, verify_speech, word_text

VERIFIER = "automatic-speech-match-v1"
SETTLED = {"content_mismatch", "speech_confidence_low"}
MAX_DIFFERENT = .25 # of the words in the script; more than this is a bad recording
MAX_ADDED = 2       # words dropped or added in one place
FACTS = frozenset("""not no never none won win wins winning lost lose loses losing tied tie beat beats beating
 defeated defeats defeat edged edges winner loser points point percent dollars minus plus hundred thousand million
 half double triple more less fewer over under than""".split())
# The recognizer writes these the same way they sound.
SAME_SOUND = {("to", "2"), ("too", "2"), ("for", "4"), ("ate", "8"), ("won", "1")}
SPELLED = {"1": "one", "2": "two", "4": "four", "8": "eight"}


class Unmatched(ValueError):
    pass


def _units(words):
    """Group words so that each group owns whole tokens ('one', 'hundred' is one number)."""
    total = _tokens(word_text(words))
    ends = [0] * len(total)
    for count in range(1, len(words) + 1):
        tokens = _tokens(word_text(words[:count]))
        for index, token in enumerate(total):
            if index >= len(tokens) or tokens[index] != token:
                # Everything from here on is not settled yet.
                for later in range(index, len(total)):
                    ends[later] = count + 1
                break
    ends = [max(1, end) for end in ends]
    units, start, index = [], 0, 0
    while index < len(total):
        last = index
        while last + 1 < len(total) and ends[last + 1] == ends[index]:
            last += 1
        units.append((index, last + 1, start, ends[index]))
        start, index = ends[index], last + 1
    return total, units


def _plain(token):
    return bool(re.fullmatch(r"[a-z]+(?:'[a-z]+)?", token)) and token not in FACTS and _tokens(token) == [token]


def _edits(script, raw, names, *, forward):
    words = raw["words"]
    heard, units = _units(words)
    wanted = _tokens(" ".join(s["text"] for s in script_segments(script)))
    owner_words = {t for name in names for t in _tokens(name) if _plain(t)}
    ranges, different = [], 0
    for kind, a1, a2, b1, b2 in SequenceMatcher(None, heard, wanted, autojunk=False).get_opcodes():
        if kind == "equal":
            continue
        old, new = heard[a1:a2], wanted[b1:b2]
        said = f"heard={' '.join(old)!r} script={' '.join(new)!r}"
        if not (len(old) == len(new) and all((w, h) in SAME_SOUND for h, w in zip(old, new))):
            if not all(_plain(t) for t in [*old, *new]):
                raise Unmatched("fact " + said)
            if set(old) & (owner_words - set(new)):
                raise Unmatched("other_owner " + said)
        if abs(len(old) - len(new)) > MAX_ADDED:
            raise Unmatched("missing_words " + said)
        different += max(len(old), len(new))
        if kind != "replace":
            # A correction replaces words, so an added or dropped word is
            # settled together with a plain neighbour.
            before = a1 > 0 and _plain(heard[a1 - 1])
            after = a2 < len(heard) and _plain(heard[a2])
            if after and (forward or not before):
                a2, b2 = a2 + 1, b2 + 1
            elif before:
                a1, b1 = a1 - 1, b1 - 1
            else:
                raise Unmatched("no_neighbour " + said)
        # Whole words only: take in the rest of any word this difference cuts.
        touched = [u for u in units if u[0] < a2 and u[1] > a1]
        first, last = min(a1, touched[0][0]), max(a2, touched[-1][1])
        b1, b2, a1, a2 = b1 - (a1 - first), b2 + (last - a2), first, last
        if ranges and a1 < ranges[-1][1]:
            ranges[-1][1], ranges[-1][3] = max(a2, ranges[-1][1]), max(b2, ranges[-1][3])
        else:
            ranges.append([a1, a2, b1, b2])
    if different > max(4, len(wanted) * MAX_DIFFERENT):
        raise Unmatched(f"too_different words={different} of={len(wanted)}")
    edits = []
    for a1, a2, b1, b2 in ranges:
        spans = [u for u in units if u[0] >= a1 and u[1] <= a2]
        # The correction format takes at most four spoken words at a time.
        pieces = ([(u[2], u[3], b1 + u[0] - a1, b1 + u[1] - a1) for u in spans] if a2 - a1 == b2 - b1
                  else [(spans[0][2], spans[-1][3], b1, b2)])
        for start, end, first, last in pieces:
            if _tokens(word_text(words[start:end])) == wanted[first:last]:
                continue
            edits.append({"start": start, "end": end, "before": word_text(words[start:end]).strip(),
                "after": "-".join(SPELLED.get(t, t) for t in wanted[first:last])})
    return edits


def automatic_review(script, raw, *, aliases=None, names=()):
    """The correction for one saved recording, or `Unmatched` with the reason."""
    from media.reviewed_speech import review_digest, review_speech
    original = verify_speech(script, raw, reviewed_aliases=aliases)
    if original["passed"]:
        raise Unmatched("already_passed")
    refused = ""
    for forward in (False, True):
        try:
            edits = _edits(script, raw, names, forward=forward) if "content_mismatch" in original["issues"] else []
            if set(original["issues"]) - SETTLED:
                raise Unmatched("issues=" + ",".join(original["issues"]))
            review = {"version": "human-listening-v1", "script_digest": review_digest(script),
                "transcript_digest": review_digest(raw), "edits": edits, "approved_issues": original["issues"]}
            review["listening_evidence"] = review_digest({"verifier": VERIFIER, **review})
            review_speech(script, raw, aliases=aliases, review=review)
            return review
        except ValueError as exc:
            refused = refused or f"{exc} [{','.join(original['issues'])}]"
    raise Unmatched(refused)
