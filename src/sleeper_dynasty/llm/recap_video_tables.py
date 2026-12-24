"""Ranks, ceilings and counts for the video script, computed by the application.

Same remedy as recap_score_tables.py for the written recap. Held video scripts
said one team had "the worst ceiling among all ten teams" when another's was
lower, "three rosters over thirty-five" when four had one, and "four others
combine for less than 20" when there were six and 31.10.
"""
from __future__ import annotations

from decimal import Decimal

from sleeper_dynasty.llm.recap_score_tables import _rank

THRESHOLDS = (5, 10, 15, 20, 25, 30, 35, 40)

GUIDANCE = """score_tables is computed by the application from the same claims. Every rank, count,
ceiling, "best", "worst", "only" or "how many" in the script must be copied from it.
Never count or rank the scores yourself, writing or reviewing; the table is right where
your count or the article differs. If it does not hold the comparison you want, leave
the comparison out, and leave out a total for "the others" unless it is listed.
Either owner may be narrated first. "Winner beats loser, winning score to losing score"
is the normal scoreline and is correct whenever each spoken_numbers field belongs to the
owner who is given that score; score_a and score_b name the source fields and say nothing
about the order of narration. Never ask for a scoreline to be read in source order.
Opening and closing carry no scores, not even shortened or rounded ones. Every score said
in a segment, kickers and defenses included, has its own spoken_numbers entry.
A review lists only errors that still stand. If checking a line shows it is correct, do
not list it."""


def _ordered(values):
    return sorted(values, key=lambda row: (-row["_n"], row["team"]))


def video_tables(claims: dict) -> dict:
    names = {o["id"]: o["name"] for o in claims.get("owners", [])}
    teams, margins, weeks, apart = [], [], {}, []
    results = [c for c in claims["claims"] if c["kind"] == "result"]
    # A game on other weeks than the rest has a total on another scale.
    shared = {o["source_id"].split(":")[1] for c in results if not c.get("nfl_weeks") for o in c["operands"]}
    for claim in claims["claims"]:
        if claim["kind"] == "result" and claim.get("nfl_weeks"):
            apart.append({"claim_id": claim["id"], "winner": names.get(claim["winner_id"]),
                "margin": claim["values"]["margin"], "nfl_weeks": claim["nfl_weeks"],
                "note": "Decided over these NFL weeks. Say so, and never rank it against the other games."})
        elif claim["kind"] == "result":
            for owner, field in zip(claim["owner_ids"], ("score_a", "score_b")):
                teams.append({"team": names.get(owner, owner), "points": claim["values"][field],
                    "field": field, "claim_id": claim["id"], "_n": Decimal(claim["values"][field])})
            margins.append({"claim_id": claim["id"], "winner": names.get(claim["winner_id"]),
                "margin": claim["values"]["margin"], "_n": Decimal(claim["values"]["margin"])})
        elif claim["kind"] == "starters":
            scores = sorted(((Decimal(o["value"]), o.get("name") or o["player_id"]) for o in claim["operands"]),
                key=lambda s: (-s[0], s[1]))
            if scores:
                weeks.setdefault(claim["id"].split(":")[1], []).append(
                    {"team": names.get(claim["owner_ids"][0], claim["owner_ids"][0]), "_s": scores})
    totals, gaps = [t["_n"] for t in teams], [m["_n"] for m in margins]
    starters = {}
    for week, rows in sorted(weeks.items()):
        if apart and shared and week not in shared:
            continue  # Only the teams of a game that began before this round.
        best = [r["_s"][0][0] for r in rows]
        everyone = [(n, player, r["team"]) for r in rows for n, player in r["_s"]]
        every = [n for n, _, _ in everyone]
        starters[week] = {
            "teams_with_a_starter_at_or_above": {str(t): sum(n >= t for n in best) for t in THRESHOLDS},
            "highest_starters": [{"rank": _rank(n, every), "player": player, "team": team, "points": str(n)}
                for n, player, team in sorted(everyone, key=lambda e: (-e[0], e[1]))[:10]],
            "teams": [{"team": r["team"], "starters_counted": len(r["_s"]),
                "best_starter": r["_s"][0][1], "best_starter_points": str(r["_s"][0][0]),
                "best_starter_rank_among_team_bests_highest_first": _rank(r["_s"][0][0], best),
                "best_starter_rank_among_team_bests_lowest_first": 1 + sum(n < r["_s"][0][0] for n in best),
                "starters_highest_first": [f"{player} {n}" for n, player in r["_s"]],
                "starters_at_or_above": {str(t): sum(n >= t for n, _ in r["_s"]) for t in THRESHOLDS},
                "starters_below": {str(t): sum(n < t for n, _ in r["_s"]) for t in THRESHOLDS}} for r in rows]}
    return {"computed_by": "application", "team_count": len(teams),
        "team_scores_highest_first": [{k: v for k, v in t.items() if k != "_n"} | {
            "rank_highest_first": _rank(t["_n"], totals),
            "rank_lowest_first": 1 + sum(n < t["_n"] for n in totals)} for t in _ordered(teams)],
        "matchup_margins_largest_first": [{k: v for k, v in m.items() if k != "_n"} | {
            "rank_largest_first": _rank(m["_n"], gaps)} for m in sorted(margins, key=lambda m: -m["_n"])],
        "starters_by_nfl_week": starters,
        **({"games_on_other_weeks_not_ranked": apart} if apart else {})}
