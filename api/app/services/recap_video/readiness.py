"""Pure fail-closed checks and immutable durable observations. No provider calls."""
from __future__ import annotations

import json
import logging

from sqlalchemy import func, select

from app.services.generation.models import LeagueSeason, LeagueSeries
from app.services.generation.recap_budget import episode_identity
from app.services.generation.recap_models import RecapEpisode, RecapObservation
from app.services.generation.store import Held, digest, dump, lock_control, resolve_policy
from app.services.recap_video.contracts import EpisodeKey, ReadinessDecision

from sleeper_dynasty.engine.lineup import BENCH_SLOTS

log = logging.getLogger(__name__)
FACT_FIELDS = ("season", "week", "period_id", "nfl_weeks", "round", "phase", "round_type",
    "expected_games", "observed_games", "schedule_revision", "participants", "pairings", "scores",
    "starters", "bracket", "dispositions", "rules", "roster_positions", "scoring_settings", "player_metadata")


def competitive_facts(snapshot: dict) -> dict:
    """Period evidence, excluding the provider's mutable current-roster state.

    Historical matchups already contain ordered starters, bench and player scores.
    The roster endpoint's lineup and cumulative standings describe today, not this
    period. Preserve raw observations for audit, but never use those live fields as
    historical facts or correction triggers.
    """
    facts = {k: snapshot.get(k) for k in FACT_FIELDS}
    # Inventory revisions cover the whole season, including unrelated future
    # games. This period's exact games, identities and completion remain facts;
    # the global revision stays in immutable source evidence only.
    facts.pop('schedule_revision', None)
    facts['participants'] = [{k: participant[k] for k in
        ('roster_id', 'owner_id', 'owner_name', 'co_owners', 'status') if k in participant}
        for participant in snapshot.get('participants') or []]
    facts['rules'] = {k: v for k, v in (snapshot.get('rules') or {}).items()
        if k not in ('leg', 'last_report', 'last_scored_leg')}
    if snapshot.get('phase') == 'regular':
        # Regular matchups establish opponents; projected playoff seeds are live.
        facts['bracket'] = {'ok': (snapshot.get('bracket') or {}).get('ok')}
    return facts


# League settings that decide who played whom and what the result was. Every
# other setting can be edited mid-season without touching a finished week.
RESULT_RULES = ("playoff_week_start", "playoff_round_type", "playoff_type", "playoff_teams",
    "num_playoff_teams", "league_average_match", "recap_provider", "end_week")


def change_view(snapshot: dict, *, bench=False) -> dict:
    """The part of a finished period that can make its recap wrong.

    competitive_facts is what a writer is given; this is what is compared. A
    manager renaming a team, an added bench slot, a corrected bench score or a
    later playoff round filling in changes the first and not the second. Each of
    those used to withdraw a correct recap and every later week with it.
    """
    round_no = snapshot.get("round")
    participants = snapshot.get("participants") or []
    elsewhere = {p.get("roster_id") for p in participants if p.get("status") == "other_schedule"}
    scores = {}
    for week, rows in (snapshot.get("scores") or {}).items():
        scores[week] = []
        for row in rows or []:
            starters, points = row.get("starters") or [], row.get("players_points") or {}
            kept = {k: row.get(k) for k in ("roster_id", "matchup_id", "starters", "points", "custom_points", "recap_status")}
            kept["starter_points"] = [points.get(pid) for pid in starters]
            if bench:
                kept["players_points"] = points
            scores[week].append(kept)
    bracket = snapshot.get("bracket") or {}
    view = {"ok": bracket.get("ok")}
    if snapshot.get("phase") != "regular":
        for name in ("winners", "losers"):
            view[name] = [{k: e.get(k) for k in ("r", "m", "t1", "t2", "w", "l", "p")}
                for e in bracket.get(name) or []
                if (round_no is None or type(e.get("r")) is int and e["r"] <= round_no)
                and not any(isinstance(e.get(t), int) and e[t] in elsewhere for t in ("t1", "t2"))]
    positions = snapshot.get("roster_positions")
    return {**{k: snapshot.get(k) for k in ("season", "week", "period_id", "nfl_weeks", "round", "phase",
            "round_type", "expected_games", "pairings", "dispositions")},
        "observed_games": [{k: g.get(k) for k in ("event_id", "home", "away", "completed")} for g in snapshot.get("observed_games") or []],
        "participants": [{k: p.get(k) for k in ("roster_id", "owner_id", "status")} for p in participants],
        "scores": scores, "bracket": view,
        "rules": {k: v for k, v in (snapshot.get("rules") or {}).items() if k in RESULT_RULES},
        "roster_positions": [p for p in positions if not isinstance(p, str) or p not in BENCH_SLOTS] if isinstance(positions, list) else positions,
        "scoring_settings": {k: v for k, v in (snapshot.get("scoring_settings") or {}).items() if v}}


def competitive_digest(snapshot: dict) -> str:
    return digest(change_view(snapshot))


async def previous_competitive_digest(db, episode) -> str:
    """Read old raw-hash observations without treating rollout as a correction.

    Only reinterpret a stored hash if its immutable observation proves the old
    binding. Unknown/mismatched evidence keeps its original fail-closed behavior.
    """
    observations = (await db.scalars(select(RecapObservation).where(
        RecapObservation.episode_id == episode.episode_id,
        RecapObservation.facts_digest == episode.facts_digest).order_by(
        RecapObservation.observed_at).limit(3))).all()
    for old in observations:
        source = json.loads(old.snapshot_json)
        if digest(source) != old.snapshot_digest:
            continue
        semantic = competitive_digest(source)
        legacy_semantic = digest({**competitive_facts(source),
                                  'schedule_revision': source.get('schedule_revision')})
        if episode.facts_digest in (semantic, digest(competitive_facts(source)), legacy_semantic,
                                    digest({k: source.get(k) for k in FACT_FIELDS})):
            return semantic
    return episode.facts_digest


def evaluate_readiness(snapshot: dict, previous: dict | None, now: int) -> ReadinessDecision:
    eligible = int(snapshot.get("eligible_at") or 0)
    fingerprint = competitive_digest(snapshot)
    def held(code):
        return ReadinessDecision(False, code, eligible, fingerprint)
    if snapshot.get("inventory_verified") is not True:
        return held("schedule_inventory_unqualified")
    expected, observed = snapshot.get("expected_games") or [], snapshot.get("observed_games") or []
    observed_ids = [g.get("event_id") for g in observed]
    if (not expected or len(expected) != len(set(expected)) or len(observed_ids) != len(set(observed_ids))
            or set(expected) != set(observed_ids)):
        return held("schedule_incomplete")
    if snapshot.get("source_errors"):
        return held("source_error")
    dispositions = snapshot.get("dispositions") or {}
    for game in observed:
        if game.get("completed") is True and game.get("status") in ("STATUS_FINAL", "STATUS_FINAL_OVERTIME"):
            continue
        decision = dispositions.get(game["event_id"], {})
        if (decision.get("authority") != "league" or not decision.get("source")
                or decision.get("decision") not in ("void", "counted")):
            return held("games_unresolved")
    if snapshot.get("bracket", {}).get("ok") is not True:
        return held("bracket_unavailable")
    if snapshot.get("participant_error"):
        return held(snapshot["participant_error"])
    participants, pairings = snapshot.get("participants") or [], snapshot.get("pairings") or []
    ids = [p.get("roster_id") for p in participants]
    covered = [rid for p in pairings for rid in p.get("rosters", [])]
    playing = {p.get("roster_id") for p in participants if p.get("status") in ("regular", "title", "placement", "consolation")}
    if (not ids or len(ids) != len(set(ids)) or any(not p.get("owner_id") for p in participants)
            or any(p.get("status") not in ("regular", "title", "placement", "consolation", "bye", "season_finished", "not_scheduled", "other_schedule") for p in participants)
            or len(covered) != len(set(covered)) or set(covered) != playing
            or any(len(p.get("rosters", [])) != 2 for p in pairings)
            or not snapshot.get("scores") or not snapshot.get("starters")):
        return held("participant_incomplete")
    from app.services.recap_video.periods import build_participants
    verified = build_participants(participants, snapshot["scores"], snapshot["bracket"], snapshot)
    if verified["participant_error"]:
        return held(verified["participant_error"])
    if (verified["starters"] != snapshot["starters"]
            or {(p["roster_id"], p["status"]) for p in verified["participants"]}
            != {(p["roster_id"], p["status"]) for p in participants}
            or {tuple(sorted(p["rosters"])) for p in verified["pairings"]}
            != {tuple(sorted(p["rosters"])) for p in pairings}):
        return held("participant_evidence_conflict")
    if not eligible or not snapshot.get("schedule_revision"):
        return held("release_time_unknown")
    if (previous is None or competitive_digest(previous) != fingerprint
            or now - int(previous.get("observed_at", now)) < 3600):
        return held("facts_unstable")
    if now < eligible:
        return held("release_not_due")
    return ReadinessDecision(True, "ready", eligible, fingerprint)


async def workflow_enabled(db, series_id: str) -> bool:
    # Text evidence is required by default; admission still checks analyst
    # authorization, activation boundaries and current league membership.
    config = await resolve_policy(db, series_id)
    feature = config["policy"]["features"].get("recap_video", {})
    return bool(config['policy'].get('recap_text_reconciliation')
                or feature and feature.get("mode") != "disabled")


async def _authority_reason(db, key, league_id, *, automatic=False, media_checkpoint=False):
    """Admission never substitutes for current policy or membership authority."""
    from app.db.models import LeagueMembership
    policy = await resolve_policy(db, key.series_id)
    if policy["blocked_by"]:
        return policy["blocked_by"][0]
    features = policy["policy"]["features"]
    text_only = policy['policy'].get('recap_text_reconciliation', False) and not media_checkpoint
    required = ('analyst',) if text_only else ('analyst', 'recap_video')
    if not text_only and (not features.get("recap_video") or features["recap_video"].get("mode") == "disabled"):
        return "recap_workflow_disabled"
    if any(not features.get(f) or features[f].get("paused") or features[f].get("mode") == "disabled"
           for f in required):
        return "recap_feature_paused"
    season = await db.get(LeagueSeason, league_id)
    if (not season or not season.verified_at or season.series_id != key.series_id or season.season != key.season
            or not await db.scalar(select(LeagueMembership.id).where(LeagueMembership.league_id == league_id).limit(1))):
        return "recap_authority_missing"
    if automatic and any(features[f].get("mode") != "automatic" for f in required):
        return "manual_approval_required"
    return ""


async def _admission_reason(db, key, snapshot, *, explicit_manual=False):
    if not await workflow_enabled(db, key.series_id):
        return "recap_workflow_disabled"
    reason = await _authority_reason(db, key, snapshot["league_id"], automatic=not explicit_manual)
    if reason:
        return reason
    series = await db.get(LeagueSeries, key.series_id)
    season = await db.get(LeagueSeason, snapshot["league_id"])
    latest_year = await db.scalar(select(func.max(LeagueSeason.season)).where(LeagueSeason.series_id == key.series_id))
    if (not series or not series.activated_at or not season or season.series_id != key.series_id
            or key.season != latest_year or season.season != key.season):
        return "historical_approval_required"
    if (snapshot.get("current_period_id", str(season.latest_week)) != key.period_id
            or snapshot["week"] < season.latest_week
            or snapshot["week"] <= series.activation_week
            or snapshot.get("eligible_at", 0) <= series.activated_at):
        # An earlier week of this season. Its recap is written without asking
        # while the monthly limit has room; another season never is.
        from app.services.generation.planner import history_auto
        if explicit_manual or not await history_auto(db, "analyst"):
            return "historical_approval_required"
    return ""


# What a repeat of the same collection may change without telling anyone
# anything new. Live rosters and settings are compared through competitive_facts.
_VOLATILE = ("observed_at", "provider_timestamps", "sources", "source_pointers", "participants", "rules")


def _same_observation(old: dict, new: dict) -> bool:
    def view(snapshot):
        return {**{k: v for k, v in snapshot.items() if k not in _VOLATILE},
            "facts": competitive_facts(snapshot),
            "sources": {name: [s.get("ok"), s.get("error"), s.get("fallback")] for name, s in
                        (snapshot.get("sources") or {}).items() if isinstance(s, dict)}}
    return digest(view(old)) == digest(view(new))


async def observe_period(db, key: EpisodeKey, snapshot: dict, now: int) -> str:
    """Caller owns transaction. Observations are append-only, even failures.

    A collection that found exactly what the last one found moves the episode's
    clock and keeps that observation, instead of storing the same week again
    every fifteen minutes.
    """
    await lock_control(db)
    if snapshot.get("season") != key.season or snapshot.get("period_id") != key.period_id:
        raise ValueError("Episode snapshot identity mismatch")
    ident = episode_identity(key.series_id, key.season, key.period_id)
    row = await db.get(RecapEpisode, ident)
    if row is None:
        row = RecapEpisode(episode_id=ident, series_id=key.series_id, season=key.season,
            period_id=key.period_id, league_id=snapshot["league_id"], week=snapshot["week"],
            round=snapshot.get("round"), nfl_weeks_json=dump(snapshot.get("nfl_weeks", [])),
            admitted_at=0, stable_since=0, observed_at=0, latest_observation_id="")
        db.add(row)
    elif row.league_id != snapshot["league_id"] or row.week != snapshot["week"] or row.nfl_weeks_json != dump(snapshot.get("nfl_weeks", [])):
        raise ValueError("Episode period membership changed; review scoring rules")
    from app.services.recap_video.corrections import withdraw_changed, bind_dependencies
    was_new = not row.latest_observation_id
    await withdraw_changed(db, row, snapshot)
    if now < row.observed_at:
        raise ValueError("Observation clock moved backwards")
    previous, old = None, None
    if row.latest_observation_id:
        old = await db.get(RecapObservation, row.latest_observation_id)
    old_snapshot = json.loads(old.snapshot_json) if old else {}
    if old and row.stable_since:
        previous = {**old_snapshot, "observed_at": row.stable_since}
    saved = {**snapshot, "observed_at": now}
    previous_lifecycle, previous_hold = row.lifecycle, row.hold
    previous_facts = await previous_competitive_digest(db, row)
    decision = evaluate_readiness(saved, previous, now)
    admission = (await _authority_reason(db, key, snapshot["league_id"]) if row.admitted_at
                 else await _admission_reason(db, key, snapshot))
    if decision.ready and not admission and not row.admitted_at:
        row.admitted_at = now
    valid = decision.code in ("ready", "facts_unstable", "release_not_due")
    same = previous is not None and competitive_digest(previous) == decision.facts_digest
    row.stable_since = (row.stable_since if same else now) if valid else 0
    row.lifecycle = "ready" if decision.ready and not admission else "held"
    row.hold = (admission or ("" if decision.ready else decision.code)) if valid else decision.code
    progressed = {"waiting_for_article", "scripting", "narration", "speech_check", "rendering", "media_check", "review", "published", "withdrawn", "correction", "video_skipped"}
    if previous_lifecycle in progressed and previous_facts == decision.facts_digest and decision.ready and not admission:
        row.lifecycle, row.hold = previous_lifecycle, previous_hold
    if valid and previous_hold in ('recap_facts_changed','recap_dependency_changed','recap_dependency_inventory_changed'):
        from app.services.recap_video.corrections import remaining_correction
        previous_hold = await remaining_correction(db, row, snapshot, previous_hold)
        if previous_hold:
            row.lifecycle, row.hold = 'correction', previous_hold
    if valid and previous_facts and previous_facts != decision.facts_digest:
        # Invalidate selection immediately; retained receipts still settle money.
        from app.services.generation.recap_models import RecapStage, RecapProviderAttempt
        stages = (await db.scalars(select(RecapStage).where(RecapStage.episode_id == ident))).all()
        for stage in stages:
            stage.state, stage.reason, stage.lease_until = "held", "recap_facts_changed", 0
            stage.generation += 1
        if stages and valid:
            row.lifecycle, row.hold = "held", "recap_facts_changed"
        for attempt in (await db.scalars(select(RecapProviderAttempt).where(
                RecapProviderAttempt.episode_id == ident, RecapProviderAttempt.state == "dispatching"))).all():
            attempt.state = "unknown"
    # A change in fingerprint algorithm is not a new artifact authority. Retain
    # the old binding when its immutable evidence proves the same period facts.
    bound_facts = row.facts_digest if not valid or (row.facts_digest and previous_facts == decision.facts_digest) else decision.facts_digest
    row.eligible_at, row.observed_at, row.facts_digest = decision.eligible_at, now, bound_facts
    from app.services.recap_video.periods import next_reconciliation
    row.next_observation_at = next_reconciliation(row.eligible_at, now)
    if (old and row.source_digest == old.snapshot_digest and old.facts_digest == decision.facts_digest
            and old.decision == (row.hold or "ready") and _same_observation(old_snapshot, saved)):
        observation = old
    else:
        row.source_digest = digest(saved)
        observation = RecapObservation(episode_id=ident, observed_at=now, snapshot_json=dump(saved),
            snapshot_digest=row.source_digest, facts_digest=decision.facts_digest,
            provider_timestamps_json=dump(saved.get("provider_timestamps", {})),
            source_pointers_json=dump(saved.get("source_pointers", {})), decision=row.hold or "ready")
        db.add(observation)
        await db.flush()
    row.latest_observation_id = observation.id
    from app.services.recap_video.automatic_correction import collect_correction
    await collect_correction(db, row)
    await bind_dependencies(db, row)
    if was_new:
        # A late-discovered earlier period becomes context for the later ones.
        # It proves nothing wrong with them, so they are bound to it and left
        # published: withdrawing them here took 25 published recaps away from
        # members on 2026-12-08, the day earlier weeks began to be collected.
        later_rows = (await db.scalars(select(RecapEpisode).where(RecapEpisode.series_id == row.series_id,
            RecapEpisode.season == row.season, RecapEpisode.week > row.week))).all()
        for later in later_rows:
            await bind_dependencies(db, later)
    log.info("Recap readiness league=%s week=%s episode=%s state=%s reason=%s due=%s", row.league_id, row.week,
        ident, row.lifecycle, row.hold, row.next_observation_at)
    return ident


def source_ready(row: RecapEpisode, snapshot: dict) -> bool:
    """Recheck two persisted observations; approval itself is not an observation."""
    return bool(row.stable_since and evaluate_readiness(snapshot,
        {**snapshot, "observed_at": row.stable_since}, row.observed_at).ready)


async def require_readiness(db, series_id: str, payload: dict, *, league_id=None,
                            allow_current_admission=False, automatic=False, media_checkpoint=False) -> RecapEpisode | None:
    """Current persisted evidence must match the immutable operation snapshot."""
    if not await workflow_enabled(db, series_id) and not payload.get("recap_facts_digest"):
        return None
    period = str(payload.get("period_id") or payload.get("week") or "")
    season = payload.get("season")
    ident = episode_identity(series_id, season, period) if type(season) is int and period else ""
    row = await db.get(RecapEpisode, ident) if ident else None
    if not row:
        raise Held("recap_readiness_missing")
    if ((league_id is not None and row.league_id != league_id) or row.week != payload.get("week")
            or payload.get("edition", {}).get("season", season) != season
            or payload.get("edition", {}).get("week", row.week) != row.week):
        raise Held("recap_episode_identity_conflict")
    key = EpisodeKey(series_id, row.season, row.period_id)
    authority = await _authority_reason(db, key, row.league_id, automatic=automatic, media_checkpoint=media_checkpoint)
    if authority:
        raise Held(authority)
    if payload.get('automatic_recap_correction'):
        from app.services.recap_video.automatic_correction import require_correction
        return await require_correction(db, row, payload)
    from app.services.recap_video.text_authority import current_source, period_local, text_source_digest
    edition = payload.get('edition', {})
    if (row.admitted_at and period_local(edition) and not media_checkpoint
            and row.hold in ('', 'facts_unstable', 'recap_facts_changed',
                             'recap_dependency_changed', 'recap_dependency_inventory_changed')):
        original = edition.get('facts', {}).get('source_snapshot')
        if original and text_source_digest(edition, original) == text_source_digest(edition, await current_source(db, row)):
            return row  # Previously admitted text inputs are unchanged; media remains held.
    if allow_current_admission and not row.admitted_at:
        observation = await db.get(RecapObservation, row.latest_observation_id)
        snapshot = json.loads(observation.snapshot_json) if observation else {}
        if not source_ready(row, snapshot):
            raise Held(evaluate_readiness(snapshot, {**snapshot, "observed_at": row.stable_since}, row.observed_at).code)
        if payload.get("recap_facts_digest") != row.facts_digest:
            raise Held("recap_facts_changed")
        reason = await _admission_reason(db, key, snapshot, explicit_manual=True)
        if reason:
            raise Held(reason)
        # Read-only validation here. The command records admission only after
        # actor checks and all other authorization checks have succeeded.
        return row
    # Media progress does not revoke settled source facts for written recaps.
    # Media failures stay on RecapStage; row.hold is source/admission authority.
    allowed = {"ready", "waiting_for_article", "scripting", "narration", "speech_check", "rendering", "media_check", "review", "published", "video_skipped"}
    if row.lifecycle not in allowed or row.hold:
        raise Held(row.hold or "recap_not_ready")
    if not row.admitted_at:
        raise Held("recap_readiness_missing")
    if payload.get("recap_facts_digest") != row.facts_digest:
        raise Held("recap_facts_changed")
    return row
