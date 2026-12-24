"""Scoring periods and full roster/bracket coverage; no guessed pairings."""
from __future__ import annotations

import logging
from collections import defaultdict
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from sleeper_dynasty.engine.playoff_phase import weeks_for_round
from sleeper_dynasty.engine.lineup import BENCH_SLOTS, SLOT_ELIGIBILITY

log = logging.getLogger(__name__)


def next_reconciliation(eligible_at: int, now: int) -> int:
    release = datetime.fromtimestamp(eligible_at or now, ZoneInfo("America/Denver"))
    friday = release.date() + timedelta(days=(4 - release.weekday()) % 7)
    cutoff = datetime.combine(friday + timedelta(days=1), time(), ZoneInfo("America/Denver"))
    return now + (900 if now < cutoff.timestamp() else 86400)


def eligible_release(last_game_day: str) -> int:
    day = date.fromisoformat(last_game_day)
    # Thursday through Monday belongs to the following Tuesday release.
    days = (1 - day.weekday()) % 7
    tuesday = day + timedelta(days=days)
    return int(datetime.combine(tuesday, time(8), ZoneInfo("America/Denver")).timestamp())


def period_release(games: list[dict], weeks: list[int]) -> int:
    """Anchor each NFL week at its first scheduled game; delayed games still
    block completion, but do not push an already-reached Tuesday another week.
    """
    return max(eligible_release(min(g["gameday"] for g in games if g["week"] == w)) for w in weeks)


def scoring_period(week: int, settings: dict, bracket: dict) -> dict:
    if settings.get('recap_provider') == 'yahoo':
        end = settings.get('end_week')
        if type(end) is not int or end not in range(1, 19):
            raise ValueError('season_end_unknown')
        if week > end:
            raise ValueError('season_finished')
    start = settings.get("playoff_week_start")
    if type(start) is not int or start not in range(1, 19):
        raise ValueError("playoff_rules_unknown")
    if week < start:
        return {"period_id": str(week), "week": week, "round": None, "phase": "regular", "nfl_weeks": [week]}
    if settings.get('recap_provider') == 'yahoo':
        # Supported Yahoo leagues use weekly matchups, including placement and
        # consolation. Result authority comes from that week's scoreboard.
        round_no = week - start + 1
        return {'period_id': f'playoff:{round_no}', 'week': week, 'round': round_no,
                'phase': 'post', 'nfl_weeks': [week], 'round_type': 0, 'provider': 'yahoo'}
    kind = settings.get("playoff_round_type")
    if type(kind) is not int or kind not in (0, 1, 2) or not bracket.get("ok"):
        raise ValueError("playoff_rules_unknown")
    if settings.get("playoff_teams", settings.get("num_playoff_teams")) not in (4, 6, 8):
        raise ValueError("playoff_format_unsupported")
    rounds = [max((e.get("r", 0) for e in bracket.get(name, [])), default=0) for name in ("winners", "losers")]
    # A two-week final makes the brackets run on different weeks whenever one
    # has more rounds than the other. The title bracket then sets the calendar;
    # build_participants leaves out the other bracket's straddling games.
    total = rounds[0] if kind == 1 and rounds[0] else max(rounds)
    if not total:
        raise ValueError("playoff_round_timing_unsupported")
    for r in range(1, total + 1):
        weeks = weeks_for_round(r, start, kind, total)
        if week in weeks:
            if max(weeks) > 18:
                raise ValueError("playoff_round_timing_unsupported")
            return {"period_id": f"playoff:{r}", "week": max(weeks), "round": r,
                    "phase": "post", "nfl_weeks": weeks, "round_type": kind}
    raise ValueError("season_finished")


def _number(value):
    if not isinstance(value, str):
        raise ValueError("score_precision_unavailable")
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError("score_invalid")
    return result


def _yahoo_pairs(rows):
    statuses, pairs, seen = {}, [], set()
    for rid, row in rows.items():
        if row.get('recap_status') == 'not_scheduled' and row.get('matchup_id') is None:
            statuses[rid] = 'not_scheduled'
            continue
        pair = row.get('recap_matchup') or {}
        ids = pair.get('rosters', [])
        if (len(ids) != 2 or len(set(ids)) != 2 or rid not in ids or any(r not in rows for r in ids)
                or pair.get('status') not in ('title', 'placement', 'consolation')
                or not pair.get('source_id')
                or any(rows[r].get('recap_matchup') != pair or rows[r].get('recap_status') for r in ids)):
            raise ValueError('yahoo_postseason_evidence_conflict')
        statuses[rid] = pair['status']
        key = frozenset(ids)
        if key not in seen:
            pairs.append(deepcopy(pair))
            seen.add(key)
    return statuses, pairs


def build_participants(rosters: list, scores: dict, bracket: dict, period: dict) -> dict:
    """Keep full source rows, including overrides/bench/ordered starter slots.

    Bracket match IDs are namespaced. Unresolved reference slots never become
    invented opponents. Non-playing roster status requires positive evidence.
    """
    out = {"participants": [], "pairings": [], "scores": deepcopy(scores), "starters": {},
           "bracket": deepcopy(bracket), "participant_error": ""}
    try:
        ids = [r["roster_id"] for r in rosters]
        if not ids or len(set(ids)) != len(ids) or any(not r.get("owner_id") for r in rosters):
            raise ValueError("participant_incomplete")
        weeks = period["nfl_weeks"]
        if any(str(w) not in scores for w in weeks):
            raise ValueError("round_incomplete")
        by_week = {}
        for w in weeks:
            rows = scores[str(w)]
            indexed = {r["roster_id"]: r for r in rows}
            if set(indexed) != set(ids) or len(rows) != len(ids):
                raise ValueError("participant_incomplete")
            by_week[w] = indexed
            out["starters"][str(w)] = {str(rid): deepcopy(row.get("starters")) for rid, row in indexed.items()}
        positions = period.get("roster_positions")
        if (not isinstance(positions, list) or not positions
                or any(not isinstance(p, str) or p not in SLOT_ELIGIBILITY and p not in BENCH_SLOTS for p in positions)
                or not any(p in SLOT_ELIGIBILITY for p in positions)):
            # The slot names are the only way to learn which league shape is missing.
            log.warning("Recap roster slots unsupported: %s", sorted({str(p) for p in positions or []}
                - set(SLOT_ELIGIBILITY) - BENCH_SLOTS))
            raise ValueError("roster_positions_unsupported")
        starter_count = sum(p not in BENCH_SLOTS for p in positions)
        phase = period["phase"]
        statuses, pairs = {}, []
        if phase == "regular":
            groups = defaultdict(list)
            for row in by_week[weeks[0]].values():
                groups[row.get("matchup_id")].append(row["roster_id"])
            if None in groups or any(len(g) != 2 for g in groups.values()):
                raise ValueError("participant_incomplete")
            pairs = [{"rosters": group, "status": "regular", "source_id": str(mid)} for mid, group in groups.items()]
            statuses = dict.fromkeys(ids, "regular")
        elif (period.get('provider') or (period.get('rules') or {}).get('recap_provider')) == 'yahoo':
            if not bracket.get('ok') or len(weeks) != 1:
                raise ValueError('yahoo_postseason_evidence_conflict')
            statuses, pairs = _yahoo_pairs(by_week[weeks[0]])
        else:
            if not bracket.get("ok"):
                raise ValueError("bracket_unavailable")
            if period.get("round_type") not in (0, 1, 2):
                raise ValueError("playoff_rules_unknown")
            round_no = period["round"]
            finished, future, bracketed, straddling = set(), set(), set(), []
            rules = period.get("rules") or {}
            # Sleeper's toilet bowl (playoff_type 0) advances the LOWER score,
            # and its bracket "w" names the team that advances, not the team
            # that won the game. A consolation bracket (1) names the winner.
            toilet_bowl = period.get("playoff_type", rules.get("playoff_type")) == 0
            for name in ("winners", "losers"):
                entries = bracket.get(name)
                if not isinstance(entries, list):
                    raise ValueError("bracket_unavailable")
                index = {e["m"]: e for e in entries}
                bracket_rounds = max((e["r"] for e in entries if type(e.get("r")) is int), default=0)
                if len(index) != len(entries):
                    raise ValueError("bracket_conflict")
                def resolve(value):
                    if type(value) is int:
                        return value
                    if isinstance(value, dict) and len(value) == 1:
                        side, match = next(iter(value.items()))
                        if side in ("w", "l"):
                            return index.get(match, {}).get(side)
                    return None
                for entry in entries:
                    r = entry.get("r")
                    if type(r) is not int or r < 1:
                        raise ValueError("bracket_conflict")
                    slots = [resolve(entry.get(side)) for side in ("t1", "t2")]
                    # Also validate explicit t*_from provenance when supplied.
                    for slot, side in zip(slots, ("t1", "t2")):
                        reference = entry.get(side + "_from")
                        if reference and resolve(reference) not in (None, slot):
                            raise ValueError("bracket_conflict")
                    if any(s is not None and s not in ids for s in slots):
                        raise ValueError("bracket_conflict")
                    bracketed.update(s for s in slots if s is not None)
                    if period["round_type"] == 1:
                        # This bracket's own calendar decides which of its rounds
                        # belong to the period; its final is the two-week one.
                        played = weeks_for_round(r, weeks[0] - round_no + 1, 1, bracket_rounds)
                        if played != weeks and set(played) & set(weeks):
                            if None in slots or len(set(slots)) != 2:
                                raise ValueError("round_unresolved")
                            straddling.append(slots)
                            continue
                        order = 0 if played == weeks else -1 if played[-1] < weeks[0] else 1
                    else:
                        order = (r > round_no) - (r < round_no)
                    if order < 0:
                        # A completed semifinal does not prove that its loser
                        # has no placement game. Only an explicit placement
                        # result fixes both participants' final bracket ranks.
                        if (type(entry.get("p")) is int and entry["p"] > 0
                                and entry.get("w") in slots and entry.get("l") in slots
                                and entry.get("w") != entry.get("l") and None not in slots):
                            finished.update(slots)
                    elif order > 0:
                        future.update(s for s in slots if s is not None)
                    else:
                        if None in slots or len(set(slots)) != 2:
                            raise ValueError("round_unresolved")
                        if any(s in statuses for s in slots):
                            raise ValueError("bracket_conflict")
                        state = "consolation" if name == "losers" else "title" if entry.get("p") in (None, 1) else "placement"
                        statuses.update(dict.fromkeys(slots, state))
                        pair = {"rosters": slots, "status": state, "source_id": f"{name}:{entry['m']}",
                            "winner": entry.get("w"), "loser": entry.get("l")}
                        if name == "losers" and toilet_bowl:
                            pair.update(winner=entry.get("l"), loser=entry.get("w"), lower_score_advances=True)
                        pairs.append(pair)
            for slots in straddling:
                if any(s in statuses for s in slots):
                    raise ValueError("bracket_conflict")
                statuses.update(dict.fromkeys(slots, "other_schedule"))
            for rid in ids:
                if rid not in statuses:
                    idle = all(by_week[w][rid].get("matchup_id") is None for w in weeks)
                    # A four-team playoff in a ten-team league can leave teams
                    # out of both brackets. No entry and no game is positive proof.
                    statuses[rid] = ("bye" if rid in future else "season_finished" if rid in finished
                                     else "not_scheduled" if rid not in bracketed and idle else "unknown")
            if "unknown" in statuses.values():
                raise ValueError("participant_status_unknown")
            for rid, status in statuses.items():
                if status in ("bye", "season_finished") and any(by_week[w][rid].get("matchup_id") is not None for w in weeks):
                    raise ValueError("pairing_conflict")
        # Every raw competitive pairing must be exactly one supported pair;
        # matching IDs within a pair alone misses IDs shared by extra owners.
        elsewhere = {rid for rid, status in statuses.items() if status == "other_schedule"}
        for w in weeks:
            groups = defaultdict(set)
            for row in by_week[w].values():
                if row.get("matchup_id") is not None:
                    groups[row["matchup_id"]].add(row["roster_id"])
            # A game that straddles this period is left out whole; one side of it
            # paired with anybody else still conflicts.
            if ({frozenset(g) for g in groups.values() if not (len(g) == 2 and g <= elsewhere)}
                    != {frozenset(p["rosters"]) for p in pairs}):
                raise ValueError("pairing_conflict")
        for pair in pairs:
            totals = []
            for rid in pair["rosters"]:
                total = Decimal(0)
                for w in weeks:
                    row = by_week[w][rid]
                    other = next(i for i in pair["rosters"] if i != rid)
                    if row.get("matchup_id") is None or row.get("matchup_id") != by_week[w][other].get("matchup_id"):
                        raise ValueError("pairing_conflict")
                    starters, points = row.get("starters"), row.get("players_points")
                    if not isinstance(starters, list) or not starters or not isinstance(points, dict):
                        raise ValueError("starter_evidence_incomplete")
                    if len(starters) != starter_count:
                        raise ValueError("starter_evidence_incomplete")
                    active = [pid for pid in starters if pid != "0"]
                    if len(active) != len(set(active)) or any(pid not in (row.get("players") or []) for pid in active):
                        raise ValueError("starter_evidence_incomplete")
                    for pid in starters:
                        if pid != "0":
                            _number(points[pid])
                    original = _number(row["points"])
                    total += _number(row["custom_points"]) if row.get("custom_points") is not None else original
                totals.append(total)
            pair.update(scope="round" if phase == "post" else "week", scores=[str(n) for n in totals],
                        result="tie" if totals[0] == totals[1] else "win")
            if phase == "post":
                if pair.get("winner") not in pair["rosters"] or pair.get("loser") not in pair["rosters"] or pair["winner"] == pair["loser"]:
                    raise ValueError("round_unresolved")
                if pair.get("lower_score_advances") and totals[0] != totals[1]:
                    # Points decide the game. Which side a toilet bowl entry
                    # moves on is not a result, so it is never checked as one.
                    order = 0 if totals[0] > totals[1] else 1
                    pair["winner"], pair["loser"] = pair["rosters"][order], pair["rosters"][1 - order]
                if totals[0] != totals[1] and pair["winner"] != pair["rosters"][0 if totals[0] > totals[1] else 1]:
                    raise ValueError("round_result_conflict")
                if totals[0] == totals[1]:
                    pair["result"] = "tiebreak_win"
            else:
                pair["winner"] = None if totals[0] == totals[1] else pair["rosters"][0 if totals[0] > totals[1] else 1]
        out["participants"] = [{**deepcopy(r), "status": statuses[r["roster_id"]]} for r in rosters]
        out["pairings"] = pairs
    except (ValueError, TypeError, KeyError, InvalidOperation) as exc:
        out["participant_error"] = str(exc) if isinstance(exc, ValueError) else "participant_incomplete"
    return out
