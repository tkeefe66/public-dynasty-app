"""Qualified independent NFL season inventory, retaining both original sources.

Qualification is technical crosschecking, not authority to void a game. Current
17-game schedules only; unknown formats fail closed rather than changing counts.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import time
from collections import Counter
from datetime import datetime

import httpx

from sleeper_dynasty.api.nfl_schedule import (NFL_TEAMS, _SCOREBOARD, EspnPaused,
                                              espn_get, espn_paused)

log = logging.getLogger(__name__)
SCHEDULE_URL = "https://raw.githubusercontent.com/nflverse/nfldata/refs/heads/master/data/games.csv"
ALIASES = {"LA": "LAR", "WAS": "WSH"}


class InventoryUnqualified(ValueError):
    def __init__(self, reason):
        super().__init__("schedule_inventory_unqualified: " + reason)


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def qualify_inventory(source: bytes, secondary: list[bytes], season: int) -> dict:
    """Require complete team/game coverage and a one-to-one second-source match."""
    try:
        reader = csv.DictReader(io.StringIO(source.decode("utf-8")))
        required = {"game_id", "season", "game_type", "week", "gameday", "gametime", "home_team", "away_team", "espn"}
        if not required.issubset(reader.fieldnames or []) or season < 2021:
            raise ValueError("unsupported schedule schema or season")
        rows = [r for r in reader if r["season"] == str(season) and r["game_type"] == "REG"]
        if len(rows) != 272 or len({r["game_id"] for r in rows}) != 272:
            raise ValueError("expected 272 unique regular-season games")
        counts = Counter(ALIASES.get(r[s], r[s]) for r in rows for s in ("home_team", "away_team"))
        if set(counts) != NFL_TEAMS or set(counts.values()) != {17}:
            raise ValueError("expected 32 teams with 17 games each")
        events = []
        for raw in secondary:
            payload = json.loads(raw)
            if not isinstance(payload.get("events"), list):
                raise ValueError("missing second-source events")
            events.extend(e for e in payload["events"] if e.get("season") == {**e.get("season", {}), "year": season, "type": 2})
        indexed = {str(e["id"]): e for e in events}
        ids = {r["espn"] for r in rows}
        if "" in ids or len(ids) != 272 or len(indexed) != len(events) or set(indexed) != ids:
            raise ValueError("second source has missing, duplicate, or extra event identities")
        games = []
        slots = set()
        for row in rows:
            event = indexed[row["espn"]]
            week = int(row["week"])
            if week not in range(1, 19) or event["week"]["number"] != week:
                raise ValueError("conflicting NFL week")
            comps = event["competitions"]
            if len(comps) != 1 or len(comps[0]["competitors"]) != 2:
                raise ValueError("ambiguous event competitors")
            teams = {c["homeAway"]: ALIASES.get(c["team"]["abbreviation"], c["team"]["abbreviation"])
                     for c in comps[0]["competitors"]}
            if set(teams) != {"home", "away"} or teams["home"] == teams["away"]:
                raise ValueError("invalid event competitors")
            for side in ("home", "away"):
                if teams[side] != ALIASES.get(row[side + "_team"], row[side + "_team"]):
                    raise ValueError("conflicting event competitors")
                if (week, teams[side]) in slots:
                    raise ValueError("team appears twice in one week")
                slots.add((week, teams[side]))
            kickoff = comps[0].get("date") or event["date"]
            dt = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                raise ValueError("kickoff lacks timezone")
            # Upstream gameday is venue/date-oriented; UTC can fall next day.
            if abs((dt.date() - datetime.fromisoformat(row["gameday"]).date()).days) > 1:
                raise ValueError("conflicting schedule dates")
            games.append({"event_id": row["espn"], "source_id": row["game_id"], "week": week,
                "home": teams["home"], "away": teams["away"], "kickoff": kickoff,
                "gameday": row["gameday"], "gametime": row["gametime"]})
        games.sort(key=lambda g: (g["week"], g["event_id"]))
        sources = {"nflverse": source.decode("utf-8"), "espn": [b.decode("utf-8") for b in secondary]}
        return {"season": season, "revision": _hash(games), "version": _hash(sources), "games": games,
            "source_bytes": sources, "provenance": {"nflverse": SCHEDULE_URL,
                "espn": [f"{_SCOREBOARD}?dates={year}&limit=1000" for year in (season, season + 1)],
                "qualification": "full-season-32x17-crosswalk-v1"}}
    except (ValueError, TypeError, KeyError, IndexError, UnicodeError) as exc:
        raise InventoryUnqualified(str(exc)) from exc


async def fetch_inventory(season: int) -> dict:
    if espn_paused():
        # Nothing can be qualified without the second source: do not download
        # the first one just to find that out.
        raise EspnPaused("ESPN refused this server less than an hour ago")
    log.info("Qualifying NFL season inventory season=%s", season)
    primary, _ = await _schedule_csv()
    async with httpx.AsyncClient(timeout=30.0) as client:
        secondary = []
        # A calendar-year query alone silently omits January regular-season games.
        for year in (season, season + 1):
            response = await espn_get(client, {"dates": year, "limit": 1000})
            secondary.append(response.content)
    return qualify_inventory(primary, secondary, season)


# --- When the second source is unreachable -------------------------------
# ESPN began refusing this server outright (403 on every call from
# 2026-12-02). The season inventory is already qualified and stored, and the
# nflverse file above carries final scores, so a transport failure falls back
# to it instead of stopping every league. A reachable ESPN that DISAGREES is
# still a conflict and never falls back.
RESULTS_TTL = 600
FINAL_AFTER = 3 * 3600  # a score this soon after kickoff is not a final
_results = {"at": 0.0, "body": b"", "stamp": ""}


async def _schedule_csv() -> tuple[bytes, str]:
    if _results["body"] and time.monotonic() - _results["at"] < RESULTS_TTL:
        return _results["body"], _results["stamp"]
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.get(SCHEDULE_URL)
        response.raise_for_status()
    _results.update(at=time.monotonic(), body=response.content, stamp=response.headers.get("date", ""))
    return _results["body"], _results["stamp"]


def results_evidence(source: bytes, season: int, week: int, inventory_games: list[dict], now: float) -> dict:
    """One week's completion evidence from nflverse, in the scoreboard's shape.

    Identities and kickoffs come from the qualified inventory, so the only new
    fact read here is whether each game has a final score. Any mismatch between
    the file and the inventory raises rather than guessing.
    """
    expected = [g for g in inventory_games if g["week"] == week]
    reader = csv.DictReader(io.StringIO(source.decode("utf-8")))
    rows = [r for r in reader if r.get("season") == str(season) and r.get("game_type") == "REG"
            and r.get("week") == str(week)]
    by_id = {r["espn"]: r for r in rows}
    if not expected or len(by_id) != len(rows) or set(by_id) != {g["event_id"] for g in expected}:
        raise ValueError("results source does not match the qualified week")
    games = []
    for game in expected:
        row = by_id[game["event_id"]]
        for side in ("home", "away"):
            if ALIASES.get(row[side + "_team"], row[side + "_team"]) != game[side]:
                raise ValueError("results source disagrees on competitors")
        kickoff = datetime.fromisoformat(game["kickoff"].replace("Z", "+00:00")).timestamp()
        final = (row.get("home_score", "").isdigit() and row.get("away_score", "").isdigit()
                 and now >= kickoff + FINAL_AFTER)
        games.append({"home": game["home"], "away": game["away"], "kickoff": game["kickoff"],
            "venue": None, "indoor": False, "event_id": game["event_id"], "completed": final,
            "status": "STATUS_FINAL" if final else "STATUS_SCHEDULED", "state": "post" if final else "pre"})
    return {"games": games, "raw": json.dumps(rows, sort_keys=True), "source": SCHEDULE_URL,
            "fallback": "nflverse_results"}


async def week_evidence(primary, season: int, week: int, inventory: dict | None) -> dict:
    """The scoreboard when it answers; nflverse results when it cannot be reached."""
    try:
        return await primary(season, week)
    except httpx.HTTPError as exc:
        if not inventory:
            raise
        # A refusal is reported once, where it happens; repeats stay quiet.
        log.log(logging.DEBUG if isinstance(exc, EspnPaused) or espn_paused() else logging.WARNING,
                "NFL scoreboard unreachable season=%s week=%s (%s); using nflverse results",
                season, week, type(exc).__name__)
        body, stamp = await _schedule_csv()
        return {**results_evidence(body, season, week, inventory["games"], time.time()),
                "provider_timestamp": stamp}
