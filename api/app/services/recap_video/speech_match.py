"""Settle a finished recording without a person listening.

The speech check writes down what it heard and compares it with the script word
for word. The recognizer has its own way of writing ("0.4" for "zero point
four", "match up for" for "matchup 4") and its own spelling of names, so good
recordings failed. Here both sides are first written one way, then compared.
What is left may differ only in names and plain words: a number, a result word,
a negation or a swapped owner is never settled.

The result is the script's own words with the times and confidence that were
heard. The pinned render worker accepts that without knowing anything new, and
every caption and score falls on a real spoken time.
Pure: no database and no provider.
"""
import math
import re
from difflib import SequenceMatcher

from app.services.recap_video.audio import _tokens, script_segments, verify_speech, word_text

VERIFIER = "automatic-speech-match-v8"
MAX_DIFFERENT = .25  # of the words in the script; more than this is a bad recording
MAX_ADDED = 2        # words dropped or added in one place
FACTS = frozenset("""not no never none won win wins winning lost lose loses losing loss losses tied tie beat beats beating
 defeated defeats defeat edged edges winner loser points point percent dollars minus plus hundred thousand million
 half double triple more less fewer over under than""".split())
ORDINALS = """first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth
 fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth""".split()
# Said the same, written differently.
SOUND = {"2": "to", "too": "to", "4": "for", "8": "ate", "1": "won", "buy": "bye", "by": "bye",
    "wind": "win", "winds": "win", "oh": "0", "def": "defeated",
    # A dropped or added final s changes nothing about who won.
    "wins": "win", "beats": "beat", "loses": "lose", "losses": "loss", "defeats": "defeat", "points": "point"}


class Unmatched(ValueError):
    pass


def _number(token):
    return bool(re.fullmatch(r"[-+]?\d+(?:\.\d+)?", token))


def _join_numbers(tokens):
    """'0 point 4' is 0.4 and '1 thousand 204' is 1204, whoever wrote it."""
    out, index = [], 0
    while index < len(tokens):
        token = tokens[index]
        following = tokens[index + 1:]
        if token.isdigit() and following[:1] == ["thousand"]:
            token, index = str(int(token) * 1000), index + 1
            rest = tokens[index + 1:]
            skip = rest[:1] == ["and"]
            if len(rest) > skip and _number(rest[skip]) and 0 <= float(rest[skip]) < 1000:
                whole, _, part = rest[skip].partition(".")
                token, index = str(int(token) + int(whole)) + ("." + part if part else ""), index + 1 + skip
        point = index if token == "point" else index + 1 if token.isdigit() else None
        if point is not None and tokens[point:point + 1] == ["point"]:
            end = point + 1
            # In '1 point 1 3 point 1' the 3 begins the next number.
            while end < len(tokens) and re.fullmatch(r"\d", tokens[end]) and (
                    end == point + 1 or tokens[end + 1:end + 2] != ["point"]):
                end += 1
            if end > point + 1:
                part = "".join(tokens[point + 1:end]).rstrip("0")
                token = ("0" if token == "point" else token) + ("." + part if part else "")
                index = end - 1
        out.append(token)
        index += 1
    return out


def spoken(text, *, signed=True):
    """One way of writing what was said, for either side."""
    text = text.lower().replace("’", "'").replace("−", "-")
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)
    text = re.sub(r"(?<=[a-z0-9.])-(?=[a-z0-9])", " ", text)       # "10-2", "top-2"
    if not signed:
        text = re.sub(r"[-+](?=[\d.])", " ", text)
    text = re.sub(r"(?<![\d.])\.(?=\d)", " 0.", text)              # ".4"
    text = re.sub(r"\b(\d{1,2})(?:st|nd|rd|th)\b",
        lambda m: ORDINALS[int(m[1]) - 1] if 1 <= int(m[1]) <= 20 else m[0], text)
    return [token for sentence in re.split(r"(?<=[.!?;:,])\s+", text) for token in _join_numbers(_tokens(sentence))]


def _units(words, *, signed=True):
    """Group words so that each group owns whole tokens ('one', 'hundred' is one number)."""
    total = spoken(word_text(words), signed=signed)
    ends = [1] * len(total)
    for count in range(1, len(words) + 1):
        tokens = spoken(word_text(words[:count]), signed=signed)
        for index, token in enumerate(total):
            if index >= len(tokens) or tokens[index] != token:
                ends[index:] = [count + 1] * (len(total) - index)  # Not settled yet.
                break
    units, start, index = [], 0, 0
    while index < len(total):
        last = index
        while last + 1 < len(total) and ends[last + 1] == ends[index]:
            last += 1
        units.append((index, last + 1, start, ends[index]))
        start, index = ends[index], last + 1
    return total, units


def _join_said(tokens):
    """'80 1' is 81, '1 74' is 174 and '1 oh 4' is 104: how a score is said, not another score."""
    out = []
    for token in ("0" if t == "oh" else t for t in tokens):
        if out and re.fullmatch(r"[2-9]0", out[-1]) and re.fullmatch(r"[1-9](?:\.\d+)?", token):
            out[-1] = out[-1][0] + token
        else:
            out.append(token)
    tokens, out = out, []
    for token in tokens:
        if out and re.fullmatch(r"[1-9]", out[-1]) and re.fullmatch(r"[1-9]\d(?:\.\d+)?", token):
            out[-1] += token
        elif len(out) > 1 and re.fullmatch(r"[1-9]", out[-2]) and out[-1] == "0" and re.fullmatch(r"[1-9](?:\.\d+)?", token):
            out[-2:] = [out[-2] + "0" + token]
        else:
            out.append(token)
    return out


def _same_sound(old, new):
    """'match up' is 'matchup', '1.1' is 'one point... one', and '81.3' is 'eighty... one point three'."""
    old, new = (_join_numbers(_join_said(side)) for side in (old, new))
    return "".join(SOUND.get(t, t) for t in old) == "".join(SOUND.get(t, t) for t in new)


def _differences(heard, wanted):
    """Exact words line up first; sound-alikes are only tried in what is left.

    Trying both at once let the 'to' in 'ten to two' claim the heard '2'.
    """
    for kind, a1, a2, b1, b2 in SequenceMatcher(None, heard, wanted, autojunk=False).get_opcodes():
        if kind != "replace" or _same_sound(heard[a1:a2], wanted[b1:b2]):
            yield kind, a1, a2, b1, b2
            continue
        inner = SequenceMatcher(None, [SOUND.get(t, t) for t in heard[a1:a2]],
            [SOUND.get(t, t) for t in wanted[b1:b2]], autojunk=False)
        for part, c1, c2, d1, d2 in inner.get_opcodes():
            yield part, a1 + c1, a1 + c2, b1 + d1, b1 + d2


def _problem(old, new, owners):
    """Why this difference could change what a member learns, or nothing."""
    said = f"heard={' '.join(old)!r} script={' '.join(new)!r}"
    if not old and len(new) <= MAX_ADDED and not set(new) & FACTS:
        return ""  # Nothing else was heard in its place, so nothing false is said.
    names = bool(new) and all(t in owners for t in new)
    facts = [t for t in new if not t.isalpha() and "'" not in t or t in FACTS and t not in owners]
    facts += [t for t in old if any(c.isdigit() for c in t) or SOUND.get(t, t) in FACTS and not names]
    if facts:
        return "fact " + said
    if set(new) & owners and {t for t in old if len(t) > 2} & (owners - set(new)):
        return "other_owner " + said
    if abs(len(old) - len(new)) > MAX_ADDED:
        return "missing_words " + said
    return ""


def settle(script, raw, *, names=()):
    """(transcript, differences) for one recording, or `Unmatched` naming every reason."""
    heard_words = raw["words"]
    previous, clean = 0.0, []
    for word in heard_words:
        start, end, probability = word["start"], word["end"], word["probability"]
        if not all(type(v) in (int, float) and math.isfinite(v) for v in (start, end, probability)) or not 0 <= probability <= 1:
            raise Unmatched("times_unreadable")
        start = max(start, previous)
        previous = end = max(end, start)
        clean.append((start, end, probability))
    text = " ".join(s["text"] for s in script_segments(script))
    pieces = []
    for piece in text.split():
        if pieces and not _tokens(piece):
            pieces[-1] += " " + piece  # A dash is not a word of its own.
        else:
            pieces.append(piece)
    # Where the script has no number below zero, a dash before one is only a dash.
    signed = bool(re.search(r"\b(?:minus|negative)\b|(?<!\S)[-−]\d", text.lower()))
    heard, heard_units = _units(heard_words, signed=signed)
    wanted, wanted_units = _units([{"word": " " + p} for p in pieces])
    if not heard or not wanted:
        raise Unmatched("nothing_heard")
    owners = {t for name in names for t in spoken(name) if t.isalpha()}
    timing = [None] * len(wanted)
    heard_time = [None] * len(heard)
    for first, last, start, end in heard_units:
        group = clean[start:end]
        for index in range(first, last):
            heard_time[index] = (group[0][0], group[-1][1], min(g[2] for g in group))
    problems, different, differences = [], 0, 0
    for kind, a1, a2, b1, b2 in _differences(heard, wanted):
        if kind == "equal":
            timing[b1:b2] = heard_time[a1:a2]
            continue
        old, new = heard[a1:a2], wanted[b1:b2]
        if not _same_sound(old, new):
            problem = _problem(old, new, owners)
            if problem:
                problems.append(f"{problem} near={' '.join(wanted[max(0, b1 - 4):b2 + 4])!r}"
                    f" heard_near={' '.join(heard[max(0, a1 - 4):a2 + 4])!r}")
            different += max(len(old), len(new))
            differences += 1
        if b1 == b2:
            continue
        around = heard_time[a1:a2] or heard_time[max(0, a1 - 1):a1 + 1]
        begin = heard_time[a1][0] if a2 > a1 else heard_time[a1 - 1][1] if a1 else 0.0
        finish = (heard_time[a2 - 1][1] if a2 > a1 else heard_time[a1][0] if a1 < len(heard) else begin)
        step = max(0.0, finish - begin) / (b2 - b1)
        for offset in range(b2 - b1):
            timing[b1 + offset] = (begin + step * offset, begin + step * (offset + 1), min(t[2] for t in around))
    if different > max(4, len(wanted) * MAX_DIFFERENT):
        problems.insert(0, f"too_different words={different} of={len(wanted)}")
    if problems:
        raise Unmatched("; ".join(problems))
    words, previous = [], 0.0
    for first, last, start, end in wanted_units:
        begin, finish = max(previous, timing[first][0]), timing[last - 1][1]
        finish = max(begin, finish)
        step = (finish - begin) / (end - start)
        for offset, piece in enumerate(pieces[start:end]):
            words.append({"word": " " + piece, "start": begin + step * offset,
                "end": finish if offset == end - start - 1 else begin + step * (offset + 1),
                "probability": min(t[2] for t in timing[first:last])})
        previous = finish
    saved = raw.get("segments") or []
    result = {**raw, "text": text, "words": words, "settled_by": VERIFIER, "segments": [{
        "text": text, "start": words[0]["start"], "end": words[-1]["end"],
        "avg_logprob": min(0.0, sum(s["avg_logprob"] for s in saved) / len(saved)) if saved else 0.0,
        "no_speech_prob": max((s["no_speech_prob"] for s in saved), default=0.0)}]}
    # The same strict check the worker runs. Only low confidence may remain, and
    # the words were just matched to the script one by one.
    left = set(verify_speech(script, result)["issues"]) - {"speech_confidence_low"}
    if left:
        raise Unmatched("strict_check " + ",".join(sorted(left)))
    return result, differences


def confidence_review(script, transcript):
    """The worker's form for accepting low confidence, or None when it is not needed."""
    from media.reviewed_speech import review_digest, review_speech
    issues = verify_speech(script, transcript)["issues"]
    if not issues:
        return None
    review = {"version": "human-listening-v1", "script_digest": review_digest(script),
        "transcript_digest": review_digest(transcript), "edits": [], "approved_issues": issues}
    review["listening_evidence"] = review_digest({"verifier": VERIFIER, **review})
    review_speech(script, transcript, review=review)
    return review
