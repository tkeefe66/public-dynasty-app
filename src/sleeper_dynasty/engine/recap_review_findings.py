"""Decide what the application can prove about a script, instead of a model.

Six video scripts were held between 2026-12-09 and 12-22, one after another.
Most of what the reviewer returned was not a finding: it asked for the source
owner's score to be read before the winner's, or listed a line and ended with
"no error, removing this issue". Those rows were sent to the repair and counted
against the script. Two things here are arithmetic, so they are settled here:

- whose score a scoreline gives to whom (score_pairing). It also catches a real
  swap, whatever the reviewer says.
- whether the reviewer itself withdrew the row (settle_review).

Everything else the reviewer reports still stands.
"""
from __future__ import annotations

import re

_WIN = ("beats|beat|tops|topped|defeats|defeated|over|handles|handled|crushes|crushed|destroys|destroyed|"
        "obliterates|obliterated|edges|edged|survives|survived|blows out|blew out|takes down|took down|"
        "knocks off|knocked off|holds off|held off|routs|routed|outscores|outscored|outlasts|outlasted")
_LOSE = "loses to|lost to|falls to|fell to|drops one to"
_TOTAL = (r"(?:(?:s|at|scores|scored|posts|posted|puts up|put up|finishes with|finished with|"
          r"finishes at|finished at|drops|dropped|wins with|wins|loses with) )?")
_DIGITS = ("zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|"
           "sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|"
           "hundred|thousand|point|minus")
_BEFORE, _AFTER = r"(?<!\w)", rf"(?! (?:{_DIGITS})\b)(?!\w)"


def _plain(text):
    return " ".join(re.sub(r"[^\w]+", " ", str(text).casefold()).split())


def _sentences(text):
    """Sentences, but a scoreline may be the sentence after its verb."""
    return [s for s in re.split(r"(?<=[.!?;])\s+|\s+[\u2014\u2013]\s+", str(text)) if s.strip()]


def score_pairing(text, claim, owners) -> tuple[str, str]:
    """'proven', 'contradicted' or 'unknown' for one matchup's two totals.

    `owners` maps owner id to the name supplied to the writer. Only plain
    constructions are read ("X beats Y, A to B", "X put up A"); anything else is
    unknown, which neither clears nor accuses.
    """
    ids, spoken = claim["owner_ids"], claim.get("spoken_values", {})
    names = [_plain(owners.get(i, "")) for i in ids]
    totals = [_plain(spoken.get(f, "")) for f in ("score_a", "score_b")]
    if (claim.get("kind") != "result" or len(ids) != 2 or not all(names) or not all(totals)
            or names[0] == names[1] or totals[0] == totals[1] or claim.get("winner_id") not in ids):
        return "unknown", ""
    total = dict(zip(names, totals))
    winner = names[ids.index(claim["winner_id"])]
    loser = names[1 - names.index(winner)]
    everyone = {_plain(n) for n in owners.values() if _plain(n)}
    either = "|".join(re.escape(t) for t in sorted(totals, key=len, reverse=True))
    who = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    line = re.compile(rf"{_BEFORE}(?P<one>{either}) (?:points )?to (?P<two>{either}){_AFTER}")
    verdict = re.compile(rf"\b(?P<x>{who}) (?:(?P<win>{_WIN})|(?P<lose>{_LOSE})) (?P<y>{who})\b")
    alone = re.compile(rf"\b(?P<x>{who}) {_TOTAL}(?P<n>{either}){_AFTER}")
    proven, wrong, given = False, [], {}
    sentences = _sentences(text)
    for index, sentence in enumerate(sentences):
        plain = _plain(sentence)
        results = list(verdict.finditer(plain))
        for found in results:
            x, y = found["x"], found["y"]
            if x == y:
                continue
            claimed = x if found["win"] else y
            following = plain[found.end():]
            score = line.search(following)
            if score is None and not following and index + 1 < len(sentences):
                score = line.match(_plain(sentences[index + 1]))
            if score is None or score["one"] == score["two"]:
                continue
            # Only a verb with its scoreline is a claim about this result; a bare
            # "if X beats Y" may be about another week.
            if claimed != winner:
                wrong.append(f"{claimed} is given the win; {winner} won")
            # "X beats Y, A to B" gives A to X. After a losing verb both orders
            # are ordinary English, so only the winner is read from it.
            if found["win"] and (score["one"], score["two"]) != (total[x], total[y]):
                wrong.append(f"{x} is given {score['one']} and {y} {score['two']}; "
                             f"{x} scored {total[x]} and {y} {total[y]}")
            elif claimed == winner:
                proven = True
        # "X 108.26, Y 153.94": one owner and one total in the same clause.
        for clause in re.split(r"[,:;.!?]", sentence):
            part = _plain(clause)
            if sum(bool(re.search(rf"\b{re.escape(n)}\b", part)) for n in everyone) != 1 or line.search(part):
                continue
            for found in alone.finditer(part):
                given.setdefault(found["x"], set()).add(found["n"])
    for name, values in given.items():
        for value in sorted(values - {total[name]}):
            wrong.append(f"{name} is given {value}; {name} scored {total[name]}")
    proven = proven or len(given) == 2
    if wrong:
        return "contradicted", "; ".join(dict.fromkeys(wrong)) + f" (winner {winner}, loser {loser})"
    return ("proven", "") if proven else ("unknown", "")


def _owner_names(claims):
    return {o["id"]: o["name"] for o in claims.get("owners", [])}


def _results(segment, claims):
    index = {c["id"]: c for c in claims["claims"]}
    return [index[i] for i in segment.get("claim_ids", []) if index.get(i, {}).get("kind") == "result"]


def swapped_scores(segment, claims) -> list[str]:
    """Every total this narration gives to the wrong owner."""
    owners = _owner_names(claims)
    checked = [score_pairing(segment["text"], claim, owners) for claim in _results(segment, claims)]
    return [detail for state, detail in checked if state == "contradicted"]


# The reviewer's own closing words. Each must stand as a sentence of its own, so
# "remove this issue by naming the right owner" or "should be withdrawn" is kept.
_WITHDRAWN = re.compile(
    r"(?:^|[.!?;\u2014\u2013]\s+|\s-\s+)"
    r"(?:no (?:(?:hard|factual|unresolved|field|coverage) )?(?:error|issue|mismatch|gap)s?"
    r"(?: here| exists?| on (?:\w+ ){0,2}\w+)?"
    r"|remov(?:e|ing)(?: this(?: (?:issue|observation|item|entry))?| from issues)?"
    r"|withdraw(?:ing)?(?: this(?: (?:issue|observation|item|entry))?)?)\s*[.!]?$", re.I)
_ABOUT_ORDER = re.compile(r"\bscore_[ab]\b|source (?:owner |operand )?order", re.I)


def _withdrawn(issue):
    return bool(_WITHDRAWN.search(str(issue.get("evidence", "")).strip()))


def _disproved(issue, segments, claims, blocked):
    """A complaint about whose total is whose, where the app proved the pairing."""
    segment = segments.get(issue.get("segment_id"))
    if segment is None or segment["id"] in blocked or not _ABOUT_ORDER.search(str(issue.get("evidence", ""))):
        return False
    quote, owners, results = str(issue.get("quote", "")), _owner_names(claims), _results(segment, claims)
    if not results:
        return False
    if any(score_pairing(segment["text"], claim, owners)[0] != "proven" for claim in results):
        return False
    if re.search(r'"?field"?\s*:\s*"?score_[ab]\b', quote) and "players_points" not in quote:
        return True  # the number records themselves, already checked field by field
    return (_plain(quote) in _plain(segment["text"])
            and any(score_pairing(quote, claim, owners)[0] == "proven" for claim in results))


def settle_review(script, claims, verdict, deterministic=()) -> tuple[list[dict], list[dict]]:
    """Split the reviewer's rows into what stands and what is already settled.

    `deterministic` holds this script's own findings; a segment with one is
    never cleared by arithmetic, and those findings are not passed through here.
    """
    segments = {s["id"]: s for s in script["segments"]}
    blocked = {i.get("segment_id") for i in deterministic}
    standing, settled = [], []
    for issue in verdict["issues"]:
        done = _withdrawn(issue) or _disproved(issue, segments, claims, blocked)
        (settled if done else standing).append(issue)
    return standing, settled


def review_accepts(script, claims, verdict) -> bool:
    """The reviewer approved, or nothing it reported is left standing.

    Refusing without reporting anything is not an approval.
    """
    standing, settled = settle_review(script, claims, verdict)
    return not standing and (bool(settled) or bool(verdict["approved"] and all(verdict["checks"].values())))
