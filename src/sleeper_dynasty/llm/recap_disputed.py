"""Remove what is still disputed after correction, and keep the rest.

A finished recap used to be thrown away when one sentence failed its last
check. Owner decision (2026-12-25): delete that sentence and publish.
"""
import re

_WORDS = re.compile(r"[a-z0-9]+(?:[.'][a-z0-9]+)*")
_SENTENCE = re.compile(r"\S.*?(?:[.!?…](?!\d)[\"'”’)*_]*(?=\s|$)|$)", re.DOTALL)
# Below this share of the article there is no longer a recap worth reading.
MIN_KEPT = 0.5


def _words(text):
    return _WORDS.findall(text.replace("’", "'").casefold())


def _sentences(text):
    """Spans of every sentence outside headings, dividers and table rows."""
    spans, offset = [], 0
    for line in text.splitlines(keepends=True):
        body = line.strip()
        if body and not body.startswith(("#", "|")) and _words(body):
            marker = re.match(r"\s*(?:[-*+]\s+|\d+[.)]\s+|>\s*)?", line).end()
            for match in _SENTENCE.finditer(line.rstrip("\n"), marker):
                if _words(match[0]):
                    spans.append((offset + match.start(), offset + match.end()))
        offset += len(line)
    return spans


def _contains(outer, inner):
    size = len(inner)
    return any(outer[i:i + size] == inner for i in range(len(outer) - size + 1))


def _matches(text, spans, quote):
    """The sentences a finding quotes. Reviewers paraphrase, so the closest
    sentence is used when no sentence holds the exact words."""
    found = set()
    for part in re.split(r"\.{3}|…|\n", quote):
        wanted = _words(part)
        if not wanted:
            continue
        for span in spans:
            has = _words(text[span[0]:span[1]])
            if _contains(has, wanted) or len(has) >= 4 and _contains(wanted, has):
                found.add(span)
    if found or not (wanted := set(_words(quote))):
        return found
    def shared(span):
        return len(wanted & set(_words(text[span[0]:span[1]])))
    best = max(spans, key=shared, default=None)
    return {best} if best and shared(best) >= max(3, 0.6 * len(wanted)) else set()


def _cut(text, spans):
    for start, end in sorted(spans, reverse=True):
        text = text[:start] + text[end:]
    lines = []
    for line in text.split("\n"):
        # A bullet or an emphasis mark whose words were all removed.
        if line.strip() and not _words(line) and re.fullmatch(r"[\s>*_+\-\d.)]*", line) and not re.fullmatch(
                r"\s*([-*_])(?:\s*\1){2,}\s*", line):
            line = ""
        lines.append(re.sub(r"(?<=\S) {2,}", " ", line).rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _failing(text, passes):
    """Sentences that make the app's own check fail, found by leaving each out."""
    bad = set()
    spans = _sentences(text)
    for paragraph in re.finditer(r"\S(?:.*?\S)?(?=\n[ \t]*\n|\s*\Z)", text, re.DOTALL):
        inside = [s for s in spans if paragraph.start() <= s[0] and s[1] <= paragraph.end()]
        if not inside or passes(paragraph[0]):
            continue
        def without(chosen):
            return _cut(paragraph[0], [(a - paragraph.start(), b - paragraph.start()) for a, b in chosen])
        single = next((s for s in inside if passes(without([s]))), None)
        bad.update([single] if single else inside)
    return bad


def drop_disputed(text, findings, passes):
    """Return (article, removed sentences, findings no sentence could be found for)."""
    spans, chosen, unplaced = _sentences(text), set(), []
    for finding in findings:
        quote = finding.get("quote", "")
        if quote == "Whole article":
            continue  # The app's own check; located below by testing.
        found = _matches(text, spans, quote)
        chosen |= found
        if not found:
            unplaced.append(finding)
    removed = [text[a:b] for a, b in sorted(chosen)]
    kept = _cut(text, chosen)
    for _ in range(3):
        if passes(kept):
            break
        bad = _failing(kept, passes)
        if not bad:
            break
        removed += [kept[a:b] for a, b in sorted(bad)]
        kept = _cut(kept, bad)
    if not passes(kept):
        raise ValueError("Analyst disputed claims could not be separated from the article; refusing publication")
    if len(_words(kept)) < MIN_KEPT * len(_words(text)):
        raise ValueError("Analyst article has too little left without its disputed claims; refusing publication")
    return kept, removed, unplaced
