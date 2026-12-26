"""Free source collection outside transactions, then fenced immutable persistence."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from decimal import Decimal

import httpx
from sqlalchemy import select

from app.services.analyst_store import AnalystStore
from app.services.generation.models import LeagueSeason
from app.services.generation.recap_models import RecapEpisode, RecapObservation, RecapScheduleInventory
from app.services.generation.store import digest, dump, lock_control
from app.services.name_override_store import NameOverrideStore
from app.services.recap_video.contracts import EpisodeKey
from app.services.recap_video.periods import carried_weeks, build_participants, observation_due, period_release, scoring_period
from app.services.recap_video import readiness
from sleeper_dynasty.api.nfl_inventory import fetch_inventory, week_evidence
from sleeper_dynasty.api.nfl_schedule import EspnPaused, fetch_week_evidence
from sleeper_dynasty.api.yahoo import YahooRateLimitError

log = logging.getLogger(__name__)


BACKFILL_PER_PASS = 3


async def refresh_player_metadata(client, cache_dir, *, force=False):
    """Free source I/O only; paid script execution reads this shared cache."""
    from sleeper_dynasty.cache import FileCache
    cache = FileCache(cache_dir / 'scoring')
    def valid(value):
        return isinstance(value, dict) and bool(value) and all(isinstance(p, dict) for p in value.values())
    if not force and valid(cache.read('players.json')):
        return
    log.info('Fetching recap player metadata source=/players/nfl')
    players = await client.get_players()
    if not valid(players):
        raise ValueError('Sleeper player metadata is incomplete; retry free source collection before preparing player narration.')
    cache.write('players.json', players)


def _scores(rows):
    for row in rows:
        for key in ("points", "custom_points"):
            if type(row.get(key)) is int:
                row[key] = str(row[key])
        for pid, value in (row.get("players_points") or {}).items():
            if type(value) is int:
                row["players_points"][pid] = str(value)
    return rows


def source_receipt(result):
    """Which source answered, and a digest of what it said, without the answer.

    Every fact taken from a response is already in the snapshot. Keeping each
    raw response and its parsed copy as well made one observation several times
    larger than its facts, about 100 MB a day across the leagues.
    """
    kept = {k: v for k, v in result.items() if k not in ("raw", "data", "games")}
    content = result.get("raw", result.get("data", result.get("games")))
    return {**kept, "content_digest": digest(content)} if content is not None else kept


def source_facts(snapshot):
    """Full competitive data for later claims, separate from any trimmed prose."""
    return readiness.competitive_facts(snapshot)


def edition_from_snapshot(snapshot, *, generated_at, facts_digest=None):
    names = {p["roster_id"]: p.get("owner_name") or p["owner_id"] for p in snapshot["participants"]}
    matchups = []
    for pair in snapshot["pairings"]:
        ids, values = pair["rosters"], pair["scores"]
        winner = pair.get("winner")
        index = ids.index(winner) if winner in ids else 0
        other = 1 - index
        margin = abs(Decimal(values[0]) - Decimal(values[1]))
        matchups.append({"winner": names[ids[index]], "loser": names[ids[other]],
            "winner_points": values[index], "loser_points": values[other], "margin": str(margin),
            "tied": winner is None, "score_tied": margin == 0, "blowout": margin >= 30,
            "nailbiter": margin <= 5, "scope": pair["scope"], "status": pair["status"],
            "result_source": pair["source_id"], "result": pair["result"]})
        if pair.get("lower_score_advances"):
            matchups[-1]["bracket_note"] = (
                "Toilet bowl: the higher score won this game, and the LOWER score moves on toward last place. "
                "In bracket.losers, w names the team that moves on, not the team that won.")
        if pair.get("nfl_weeks"):
            first, last = pair["nfl_weeks"][0], pair["nfl_weeks"][-1]
            matchups[-1]["nfl_weeks"] = pair["nfl_weeks"]
            matchups[-1]["schedule_note"] = (
                (f"This game was played over NFL weeks {first} and {last} and decided by the two-week total."
                 if first != last else f"This game was played in NFL week {first} only.")
                + " Its weeks differ from the other games in this recap: these teams' scores from any other week"
                  " do not count in it, and its totals are not comparable with theirs.")
    halfway = [{"teams": [{"team": names[rid], "points_so_far": points} for rid, points in zip(game["rosters"], game["scores"])],
        "nfl_weeks": game["nfl_weeks"], "weeks_played": game["weeks_played"], "result_source": game["source_id"],
        "note": f"Unfinished two-week game. Week {game['nfl_weeks'][-1]} still counts, so nobody has won or lost it yet."
                + (" Toilet bowl: the higher two-week total wins the game and the LOWER total moves on toward last place."
                   if game.get("lower_score_advances") else "")}
        for game in snapshot.get("in_progress") or []]
    facts = {"week": snapshot["week"], "period_id": snapshot["period_id"], "text_contract": "period-text-v1",
        "league_name": snapshot.get("league_name", "League"), "matchups": matchups,
        "standings": [], "high_scorer": None, "low_scorer": None,
        "bench_regret": [], "lucky": [], "unlucky": [], "heroes": [], "goats": [], "busts": [],
        "lineups": [], "standings_race": {"available": False}, "bets": {"available": False},
        "player_context": {}, "participant_coverage": source_facts(snapshot)["participants"],
        "source_snapshot": source_facts(snapshot), "recap_facts_digest": facts_digest or readiness.competitive_digest(snapshot),
        **({"games_in_progress": halfway} if halfway else {}),
        "result_scope": "Complete scoring round" if snapshot["phase"] == "post" else "Completed week"}
    return {"season": snapshot["season"], "week": snapshot["week"], "league_name": facts["league_name"],
        "generated_at": datetime.fromtimestamp(generated_at, timezone.utc).isoformat(),
        "model": "verified-period-v1", "edition_type": "results",
        "markdown": "Private verified scoring-period evidence. Awaiting reviewed Analyst publication.",
        "facts": facts, "outlook": None, "lore": None}


async def _persist_inventory(db, inventory, now):
    await lock_control(db)
    previous = await db.scalar(select(RecapScheduleInventory).where(
        RecapScheduleInventory.season == inventory["season"]).order_by(RecapScheduleInventory.qualified_at).limit(1))
    if previous:
        old = json.loads(previous.inventory_json)
        if {g["event_id"] for g in old["games"]} != {g["event_id"] for g in inventory["games"]}:
            raise ValueError("schedule_inventory_unqualified: event identities changed; review crosswalk")
    same = await db.scalar(select(RecapScheduleInventory).where(
        RecapScheduleInventory.season == inventory["season"], RecapScheduleInventory.revision == inventory["revision"]))
    if same:
        return same.version
    db.add(RecapScheduleInventory(version=inventory["version"], season=inventory["season"],
        revision=inventory["revision"], qualified_at=now, inventory_json=dump(inventory)))
    await db.flush()
    return inventory["version"]


async def stored_inventory(db, season: int):
    """The newest inventory already qualified for this season, with its version."""
    row = await db.scalar(select(RecapScheduleInventory).where(
        RecapScheduleInventory.season == season).order_by(RecapScheduleInventory.qualified_at.desc()).limit(1))
    return (json.loads(row.inventory_json), row.version) if row else None


async def _settled_games(db, episode_id) -> dict:
    """Games this episode already recorded as final, exactly as first recorded.

    A final is a fact. Keeping its first record stops a change of source (or of
    one provider's label for the same final) reading as changed recap facts.
    """
    old = await db.scalar(select(RecapObservation).where(
        RecapObservation.episode_id == episode_id, RecapObservation.snapshot_json.contains('"STATUS_FINAL'))
        .order_by(RecapObservation.observed_at.desc()).limit(1))
    if not old:
        return {}
    return {g["event_id"]: g for g in json.loads(old.snapshot_json).get("observed_games") or []
            if g.get("completed") is True}


class WeekFailed(RuntimeError):
    """One week's own source failed, and that week already recorded it."""


async def collect_recap(client, league_id, cache_dir, fence, now: int, *, force=False) -> bool:
    """Invalidation also covers malformed source shapes and unexpected errors."""
    try:
        return await _collect_recap(client, league_id, cache_dir, fence, now, force=force)
    except Exception as exc:
        # A failed read of one week says nothing about the others. Holding them
        # all cost ten earlier weeks a day each on 2026-12-25.
        if fence is not None and not isinstance(exc, WeekFailed):
            async with fence() as db:
                rows = list((await db.scalars(select(RecapEpisode).where(
                    RecapEpisode.league_id == league_id, RecapEpisode.observed_at < now,
                    RecapEpisode.lifecycle != "complete"))).all())
                for row in rows:
                    old = await db.get(RecapObservation, row.latest_observation_id)
                    if old:
                        failed = {**json.loads(old.snapshot_json), "source_errors": ["collector_exception:" + type(exc).__name__]}
                        await readiness.observe_period(db, EpisodeKey(row.series_id, row.season, row.period_id), failed, now)
        log.exception("Recap collection failed league=%s; review source error and retry", league_id)
        raise RuntimeError("recap_collection_failed: " + str(exc)) from exc


def pair_detached_owner(rosters, users, league_id=""):
    """Sleeper sometimes drops the link between a team and its manager while
    keeping both. With exactly one team without an owner and exactly one member
    without a team there is one possible pairing; anything else is left alone."""
    if not isinstance(rosters, list) or not isinstance(users, list):
        return rosters
    try:
        loose = [r for r in rosters if not r.get("owner_id")]
        held = {r.get("owner_id") for r in rosters} | {c for r in rosters for c in r.get("co_owners") or []}
        free = [u["user_id"] for u in users if u.get("user_id") and u["user_id"] not in held]
    except (AttributeError, KeyError, TypeError):
        return rosters
    if len(loose) != 1 or len(free) != 1:
        return rosters
    log.warning("Recap paired ownerless team league=%s roster=%s with its one unattached member",
                league_id, loose[0].get("roster_id"))
    return [{**r, "owner_id": free[0]} if r is loose[0] else r for r in rosters]


async def _collect_recap(client, league_id, cache_dir, fence, now: int, *, force=False) -> bool:
    """True means workflow handled this league, including held/no-due periods.

    Source failures commit an invalidating observation before raising to the
    owning free job. No transaction stays open across external HTTP calls.
    """
    if fence is None:
        return False
    async with fence() as db:
        if db is None:
            return False  # Standalone legacy/test writers have no durable workflow.
        season = await db.get(LeagueSeason, league_id)
        if not season or not await readiness.workflow_enabled(db, season.series_id):
            return False
        series_id = season.series_id
        existing = list((await db.scalars(select(RecapEpisode).where(
            RecapEpisode.league_id == league_id, RecapEpisode.season == season.season,
            RecapEpisode.lifecycle != "complete"))).all())
        due = [r for r in existing if force or observation_due(r, now)]
        known = set((await db.scalars(select(RecapEpisode.period_id).where(
            RecapEpisode.league_id == league_id, RecapEpisode.season == season.season))).all())
        from app.services.generation.planner import history_auto
        catch_up = await history_auto(db, "analyst", now)
    episode_ids = {r.period_id: r.episode_id for r in existing}
    sources = {}
    async def fetch(name, path):
        try:
            result = await client.get_recap_source(path)
        except YahooRateLimitError:
            raise  # Preserve Retry-After for the free worker; stop further reads.
        except Exception:
            log.exception("Recap source collection failed source=%s", path)
            result = {"ok": False, "source": path, "error": "source_exception"}
        expected_type = dict if name in ("state", "league") else list
        if result.get("ok") and not isinstance(result.get("data"), expected_type):
            result = {**result, "ok": False, "error": "invalid_shape"}
        sources[name] = result
        return result.get("data") if result.get("ok") else None
    state = await fetch("state", "/state/nfl")
    league = await fetch("league", f"/league/{league_id}")
    rosters = await fetch("rosters", f"/league/{league_id}/rosters")
    users = await fetch("users", f"/league/{league_id}/users")
    rosters = pair_detached_owner(rosters, users, league_id)
    winners = await fetch("winners", f"/league/{league_id}/winners_bracket")
    losers = await fetch("losers", f"/league/{league_id}/losers_bracket")
    bracket = {"ok": isinstance(winners, list) and isinstance(losers, list),
               "winners": winners, "losers": losers}
    periods = {r.period_id: {"period_id": r.period_id, "week": r.week, "round": r.round,
        "nfl_weeks": json.loads(r.nfl_weeks_json), "phase": "post" if r.round else "regular"} for r in due}
    settings = (league or {}).get("settings") or {}
    errors = [f"{name}:{s.get('error', 'invalid_shape')}" for name, s in sources.items() if not s.get("ok")]
    if league and str(league.get("season")) != str(season.season):
        errors.append("league_season_identity_conflict")
    # A current week this app cannot model says nothing about earlier weeks, so
    # it never becomes one of their source errors.
    current_failure = []
    current_period_id, current_week = "", 0
    if state and league and int(state.get("season", 0)) == int(league.get("season", 0)):
        week = min(18, int(state.get("week", 0)) - 1)
        current_week = week
        if week > 0:
            try:
                current = scoring_period(week, settings, bracket)
                current_period_id = current["period_id"]
                # Reconciliation cadence belongs to an episode, never discovery.
                # Check current source identity even while yesterday's episode sleeps.
                if force or current_period_id in periods or not any(
                    r.period_id == current_period_id for r in existing
                ):
                    periods[current_period_id] = current
            except ValueError as exc:
                if str(exc) in ("playoff_round_timing_unsupported", "playoff_format_unsupported"):
                    # Retrying cannot change a league's playoff format.
                    log.warning("Postseason recap unsupported league=%s week=%s reason=%s; continuing earlier weekly reconciliation",
                                league_id, week, exc)
                elif str(exc) != "season_finished":
                    current_failure.append(str(exc))
        if catch_up:
            # Earlier weeks of this season nobody collected. Newest first, a
            # few per pass, so one collection stays small. A week whose rules
            # cannot be read is skipped, never guessed.
            added = 0
            for past in range(week - 1, 0, -1):
                if added >= BACKFILL_PER_PASS:
                    break
                try:
                    earlier = scoring_period(past, settings, bracket)
                except ValueError:
                    continue
                if earlier["period_id"] not in known and earlier["period_id"] not in periods:
                    periods[earlier["period_id"]] = earlier
                    added += 1
    if not isinstance(rosters, list) or not isinstance(users, list):
        errors.append("participant_inventory_unavailable")
    if existing and not periods and not errors and not current_failure:
        return True
    inventory = None
    try:
        inventory = await fetch_inventory(season.season)
        async with fence() as db:
            inventory_version = await _persist_inventory(db, inventory, now)
    except Exception as exc:
        stored = None
        if isinstance(exc, httpx.HTTPError):
            # Unreachable is not disagreement: keep the inventory already qualified.
            async with fence() as db:
                stored = await stored_inventory(db, season.season)
        if stored:
            inventory, inventory_version = stored
            # A refusal is reported once where it happens, not once per league.
            log.log(logging.DEBUG if isinstance(exc, EspnPaused) else logging.WARNING,
                    "Recap schedule source unreachable league=%s (%s); using stored inventory revision=%s",
                        league_id, type(exc).__name__, inventory.get("revision", "")[:12])
        else:
            errors.append("schedule_inventory_unqualified:" + type(exc).__name__)
            log.exception("Recap schedule qualification failed league=%s; retry source collection", league_id)
            inventory = None
    if not periods:
        if errors or current_failure:
            raise RuntimeError("recap_collection_failed: " + "; ".join([*errors, *current_failure]))
        return True
    try:
        await refresh_player_metadata(client, cache_dir, force=force)
    except Exception:
        # Optional names never fabricate facts or stop independently valid
        # article/source observations. The next free collection retries.
        log.exception('Recap player metadata unavailable; retry free collection before player narration league=%s', league_id)
    aliases = NameOverrideStore(cache_dir=cache_dir).read(league_id)
    names = {u["user_id"]: (u.get("metadata") or {}).get("team_name") or u.get("display_name") or u["user_id"] for u in users or []}
    roster_data = [{**r, "owner_name": aliases.get(r.get("owner_id"), names.get(r.get("owner_id"), r.get("owner_id")))} for r in rosters or []]
    failure = [*errors, *current_failure]
    for period in periods.values():
        period.setdefault("round_type", settings.get("playoff_round_type"))
        period.setdefault('provider', settings.get('recap_provider'))
        period.setdefault("playoff_type", settings.get("playoff_type"))
        period["roster_positions"] = (league or {}).get("roster_positions")
        scores, observed, period_errors = {}, [], list(errors)
        settled = None
        period_sources = dict(sources)
        expected = [g for g in (inventory or {}).get("games", []) if g["week"] in period["nfl_weeks"]]
        for week in period["nfl_weeks"]:
            raw = await fetch(f"matchups:{week}", f"/league/{league_id}/matchups/{week}")
            period_sources[f"matchups:{week}"] = sources[f"matchups:{week}"]
            if isinstance(raw, list):
                scores[str(week)] = _scores(raw)
            else:
                period_errors.append(f"matchups:{week}:unavailable")
            try:
                evidence = await week_evidence(fetch_week_evidence, season.season, week, inventory)
                period_sources[f"scoreboard:{week}"] = evidence
                by_id = {g["event_id"]: g for g in expected if g["week"] == week}
                if settled is None and episode_ids.get(period["period_id"]) and (evidence.get("fallback") or any(
                        g.get("completed") is True and g.get("status") != "STATUS_FINAL" for g in evidence["games"])):
                    async with fence() as db:
                        settled = await _settled_games(db, episode_ids[period["period_id"]])
                for game in evidence["games"]:
                    first = (settled or {}).get(game["event_id"])
                    if first and game.get("completed") is True:
                        # Only the label is kept. Teams and kickoff come from the
                        # current source and are checked against the inventory:
                        # an old record of them reads as a schedule conflict once
                        # the inventory has been revised.
                        game = {**game, **{k: first[k] for k in ("status", "completed", "state") if k in first}}
                    original = by_id.get(game["event_id"])
                    if original and any(game.get(k) != original.get(k) for k in ("home", "away", "kickoff")):
                        period_errors.append("schedule_identity_conflict")
                    observed.append({k: game.get(k) for k in ("event_id", "home", "away", "kickoff", "status", "completed", "state")})
            except Exception:
                period_errors.append(f"scoreboard:{week}:unavailable")
                log.exception("Recap scoreboard failed league=%s week=%s", league_id, week)
        if period["phase"] == "post" and period.get("provider") != "yahoo":
            period.setdefault("playoff_week_start", settings.get("playoff_week_start"))
        for week in carried_weeks(bracket, period):
            # The first half of a two-week toilet bowl game that ends here.
            raw = await fetch(f"matchups:{week}", f"/league/{league_id}/matchups/{week}")
            period_sources[f"matchups:{week}"] = sources[f"matchups:{week}"]
            if isinstance(raw, list):
                scores[str(week)] = _scores(raw)
            else:
                period_errors.append(f"matchups:{week}:unavailable")
        built = build_participants(roster_data, scores, bracket, period)
        snapshot = {**period, **built, "league_id": league_id, "league_name": (league or {}).get("name", "League"),
            "current_period_id": current_period_id,
            "scoring_settings": (league or {}).get("scoring_settings"),
            "player_metadata": {"available": False, "reason": "Player names and eligible positions require source enrichment before player/counterfactual claims."},
            "season": season.season, "rules": settings, "dispositions": {},
            "inventory_verified": inventory is not None, "expected_games": sorted(g["event_id"] for g in expected),
            "observed_games": sorted(observed, key=lambda g: g["event_id"]),
            "schedule_revision": (inventory or {}).get("revision", ""), "source_errors": period_errors,
            "eligible_at": period_release(expected, period["nfl_weeks"]) if expected and all(any(g["week"] == w for g in expected) for w in period["nfl_weeks"]) else 0,
            "sources": {name: source_receipt(s) for name, s in period_sources.items()}, "source_pointers": {"inventory_version": inventory_version if inventory else None},
            "provider_timestamps": {name: s.get("provider_timestamp", "") for name, s in period_sources.items()}}
        async with fence() as db:
            ident = await readiness.observe_period(db, EpisodeKey(series_id, season.season, period["period_id"]), snapshot, now)
            row = await db.get(RecapEpisode, ident)
            if row.lifecycle == "ready" or (row.hold == "manual_approval_required" and readiness.source_ready(row, snapshot)):
                store = AnalystStore(cache_dir)
                with store.claim(league_id) as claimed:
                    if not claimed:
                        raise RuntimeError("recap_collection_failed: archive busy; retry")
                    if not store.edition_path(league_id, row.season, row.week).exists():
                        store.save(league_id, edition_from_snapshot(snapshot, generated_at=row.admitted_at or row.observed_at,
                            facts_digest=row.facts_digest))
        if catch_up and period["week"] < current_week:
            # An earlier week whose own source is missing or disputed is held
            # by itself. It must not fail the collection the current week's
            # recap depends on. Errors shared by every week are already counted.
            own = [e for e in period_errors if e not in errors]
            if own:
                log.warning("Recap catch-up week held league=%s week=%s: %s", league_id, period["week"], "; ".join(own))
        else:
            failure.extend(period_errors)
    if failure:
        raise (RuntimeError if errors else WeekFailed)("; ".join(dict.fromkeys(failure)))
    return True
