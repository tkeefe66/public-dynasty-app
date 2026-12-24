"""Ranks and counts computed by the application, so no model has to count.

Thirty logged factual-review rejections between 2026-11-10 and 2026-12-01
were almost all one family: "second-highest score", "beats five of the other
eleven", "three starters cleared 20". The writer miscounted, and the reviewer
recounted and was wrong as well (one draft was "corrected" to 7, then 8, then
9 for the same figure), which spent the whole correction allowance and failed
paid jobs. Every figure here is a pure function of the saved scores.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

BELOW = (5, 10, 15, 20)
THRESHOLDS = (10, 15, 20, 25, 30, 40)


def _number(value):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return result if result.is_finite() else None


def _rank(value, values) -> int:
    """Competition rank, 1 = highest; equal scores share a rank."""
    return 1 + sum(1 for other in values if other > value)


def _teams(packet: dict) -> list[dict]:
    sides = []
    for index, matchup in enumerate(packet.get("matchups") or []):
        pair = [(matchup.get("winner"), _number(matchup.get("winner_points")), matchup.get("winner_points")),
                (matchup.get("loser"), _number(matchup.get("loser_points")), matchup.get("loser_points"))]
        if any(name is None or number is None for name, number, _ in pair):
            return []
        for name, number, shown in pair:
            sides.append({"team": name, "points": shown, "_n": number, "_m": index,
                          "result": "tie" if matchup.get("tied") else "win" if name == matchup.get("winner") else "loss"})
    totals = [s["_n"] for s in sides]
    tops = {}
    for side in sides:
        tops[side["_m"]] = max(tops.get(side["_m"], side["_n"]), side["_n"])
    rows = []
    for side in sorted(sides, key=lambda s: (-s["_n"], str(s["team"]))):
        others = [top for index, top in tops.items() if index != side["_m"]]
        rows.append({
            "team": side["team"], "points": side["points"], "result": side["result"],
            "rank_highest_first": _rank(side["_n"], totals),
            "rank_lowest_first": 1 + sum(1 for other in totals if other < side["_n"]),
            "other_teams_outscored": sum(1 for other in totals if other < side["_n"]),
            "other_teams_total": len(totals) - 1,
            "other_matchups_whose_top_score_it_beats": sum(1 for top in others if top < side["_n"]),
            "other_matchups_total": len(others),
        })
    return rows


def _margins(packet: dict) -> list[dict]:
    rows = []
    for matchup in packet.get("matchups") or []:
        margin = _number(matchup.get("margin"))
        if margin is None:
            return []
        rows.append({"winner": matchup.get("winner"), "loser": matchup.get("loser"),
                     "margin": matchup.get("margin"), "_n": abs(margin)})
    values = [r["_n"] for r in rows]
    return [{"winner": r["winner"], "loser": r["loser"], "margin": r["margin"],
             "rank_largest_first": _rank(r["_n"], values),
             "rank_closest_first": 1 + sum(1 for other in values if other < r["_n"])}
            for r in sorted(rows, key=lambda r: -r["_n"])]


def _starters(packet: dict, below: bool = False) -> dict:
    """Per NFL week: every team's starters, already sorted and counted."""
    source = packet.get("source_snapshot") or {}
    names = {p.get("roster_id"): p.get("owner_name") or p.get("owner_id")
             for p in source.get("participants") or []}
    weeks = {}
    period = {str(w) for w in source.get("nfl_weeks") or []}
    for week, rows in (source.get("scores") or {}).items():
        teams, everyone = [], []
        for row in rows or []:
            points = row.get("players_points") or {}
            scores = []
            for player in row.get("starters") or []:
                # Slot "0" is an empty starting slot: it scored nothing.
                number = Decimal(0) if player == "0" else _number(points.get(player))
                if number is None:
                    return {}
                scores.append((number, "empty slot" if player == "0" else str(player)))
            scores.sort(key=lambda s: -s[0])
            owner = names.get(row.get("roster_id"), row.get("roster_id"))
            everyone.extend((number, owner, player) for number, player in scores)
            teams.append({"team": owner, "starters": len(scores),
                "starter_points_highest_first": [str(number) for number, _ in scores],
                "starters_at_or_above": {str(t): sum(1 for number, _ in scores if number >= t) for t in THRESHOLDS},
                "starters_at_zero": sum(1 for number, _ in scores if number == 0),
                "_top": scores[0][0] if scores else None})
            if below:
                teams[-1]["starters_below"] = {str(t): sum(1 for number, _ in scores if number < t) for t in BELOW}
        if not everyone:
            continue
        values = [number for number, _, _ in everyone]
        for team in teams:
            top = team.pop("_top")
            team["top_starter_rank_in_league"] = _rank(top, values) if top is not None else None
        leaders = sorted(everyone, key=lambda e: -e[0])[:10]
        if period and str(week) not in period:
            # The first half of a two-week toilet bowl game. Only its teams are
            # here, so nothing in it can be ranked against the league.
            for team in teams:
                team.pop("top_starter_rank_in_league")
            weeks[str(week)] = {"only_teams_whose_game_began_this_week": True, "teams": teams}
            continue
        weeks[str(week)] = {
            "highest_individual_starters": [
                {"rank": _rank(number, values), "team": owner, "player_id": player, "points": str(number)}
                for number, owner, player in leaders],
            "teams": teams,
        }
    return weeks


def score_tables(packet: dict, *, below: bool = False) -> dict:
    """`below` adds counts under a threshold; saved requests replay without it."""
    # A game played over other weeks than the rest has a total on another scale.
    apart = [m for m in packet.get("matchups") or [] if m.get("nfl_weeks")]
    if apart:
        packet = {**packet, "matchups": [m for m in packet["matchups"] if not m.get("nfl_weeks")]}
    teams = _teams(packet)
    return {
        "computed_by": "application",
        "team_scores_highest_first": teams,
        "team_count": len(teams),
        "matchup_margins_largest_first": _margins(packet),
        "blowouts": sum(1 for m in packet.get("matchups") or [] if m.get("blowout") is True),
        "nailbiters": sum(1 for m in packet.get("matchups") or [] if m.get("nailbiter") is True),
        "starters_by_nfl_week": _starters(packet, below),
        **({"games_on_other_weeks_not_ranked": [{k: m.get(k) for k in
            ("winner", "loser", "winner_points", "loser_points", "margin", "nfl_weeks")} for m in apart]} if apart else {}),
    }
