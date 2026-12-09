"""Observe free snapshots. Only semantic events can authorize managed work."""
import json
from datetime import datetime
from pathlib import Path

from sqlalchemy import func, select

from app.services.generation.artifacts import import_artifact, overlay, subject_key
from app.services.generation.models import (
    ArtifactHead,
    GenerationCandidate,
    GenerationOperation,
    LeagueSeason,
    LeagueSeries,
    stamp,
)
from app.services.generation.policy import supports_feature
from app.services.generation.registry import register_entry
from app.services.generation.store import digest, dump, lock_control


# Older content is written without asking, inside the monthly limit. Stories
# and blurbs are cheap and stop once half the limit is committed. The Weekly
# Analyst costs far more per week, and its owner asked for the whole season
# with no approvals, so it may use three quarters. The rest of the limit is
# kept for the content this month's new games and trades need.
HISTORY_AUTO = ("trade_story", "gm_rating_blurb", "franchise_blurb", "analyst")
_KEEP_FREE = {"analyst": 4}  # the limit divided by this is never spent on history
_history_memo: dict = {}


async def history_auto(db, feature, now=None) -> bool:
    """True while old content of this kind may be written without approval.

    It needs a monthly limit to be set, and it stops once the share of that
    limit kept for new content is all that is left.
    """
    if feature not in HISTORY_AUTO:
        return False
    now = stamp() if now is None else now
    if _history_memo.get("until", 0) <= now or _history_memo.get("db") != id(db.bind):
        from app.services.generation.recap_budget import _app_balance, _obligations
        app = await _app_balance(db, await _obligations(db), now)
        _history_memo.update(until=now + 30, db=id(db.bind), cap=app["month_microusd"],
                             left=app["balance"]["remaining_microusd"])
    cap, left = _history_memo["cap"], _history_memo["left"]
    return bool(cap) and left is not None and left * _KEEP_FREE.get(feature, 2) > cap


async def history_allowed(db, series_id, feature, payload, now=None) -> bool:
    """history_auto, narrowed for the Weekly Analyst to the season being played.

    Stories and blurbs cover a league's whole past. A recap of a season that
    ended is a different purchase nobody asked for.
    """
    if feature == "analyst":
        current = await db.scalar(select(func.max(LeagueSeason.season)).where(
            LeagueSeason.series_id == series_id))
        if not current or payload.get("season") != current:
            return False
    return await history_auto(db, feature, now)


async def observe(db, *, series_id, league_id, feature, subject, event, payload):
    await lock_control(db)
    series = await db.get(LeagueSeries, series_id)
    # Summaries keep the newest desired snapshot. Started jobs retain their own immutable copy.
    key = subject_key("candidate", subject, "latest" if feature.endswith("blurb") else event)
    row = await db.get(GenerationCandidate, key)
    if row and row.event > event:
        return row
    if row and row.event == event:
        payload = {**payload, "event_at": json.loads(row.payload_json).get("event_at", 0)}
    if row is None:
        row = GenerationCandidate(key=key, series_id=series_id, league_id=league_id,
            feature=feature, subject=subject, event=event)
        db.add(row)
    snapshot_digest = digest(payload)
    if row.digest and row.digest != snapshot_digest:
        row.revision += 1
    row.event, row.payload_json, row.digest = event, dump(payload), snapshot_digest
    row.hold = ""
    event_at = int(payload.get("event_at") or 0)
    week = int(payload.get("week") or 0)
    video_season = False
    if feature == "recap_video":
        # A league the owner named for videos gets one for every week of the
        # season being played; the video spending limits are what bound it.
        from app.services.recap_video.video_scope import whole_season
        video_season = await whole_season(db, series_id, payload)
    if not series.activated_at:
        row.hold = "historical_approval_required"
    elif ((event_at <= series.activated_at
            or (feature != "trade_story" and week <= series.activation_week))
            and not video_season
            and not await history_allowed(db, series_id, feature, payload)):
        row.hold = "historical_approval_required"
    if feature == "recap_video" and not row.hold and not video_season:
        # Anywhere else a video for an earlier week still waits for the owner.
        current = await db.get(LeagueSeason, league_id)
        if current and week < current.latest_week:
            row.hold = "historical_approval_required"
    head = await db.get(ArtifactHead, subject)
    if head and head.hold:
        row.hold = head.hold
    pending = await db.scalar(select(GenerationOperation).where(
        GenerationOperation.subject == subject,
        GenerationOperation.state.in_(("needs_attention", "held"))).limit(1))
    if pending:
        row.hold = "subject_needs_attention"
    if not row.hold or row.hold in ("historical_approval_required", "missed_event_approval_required"):
        from app.services.generation.candidate_status import (
            replacement_requires_approval,
        )
        # A replacement once sent for review stays manual, except where the
        # owner has dropped approvals for this kind of content altogether.
        if (await replacement_requires_approval(db, subject, event)
                and not video_season
                and not await history_allowed(db, series_id, feature, payload)):
            row.hold = "manual_approval_required"
    if not row.hold:
        row.eligible_at = stamp()
    await db.flush()
    return row


def automatic_reason(season, feature, payload, now):
    scope = payload.get("target", {}).get("scope")
    if scope and scope not in ("all", str(season.season)):
        return "historical_approval_required"
    if payload.get("phase") not in (None, "regular"):
        return "historical_approval_required"
    if feature == "trade_story":
        if int(payload.get("event_at") or 0) < now - 7 * 86400:
            return "historical_approval_required"
    elif not season.latest_week or payload.get("week") != season.latest_week:
        return "missed_event_approval_required"
    return ""


async def automatic_eligibility(db, season, feature, payload, now):
    if feature == "recap_video":
        from app.services.recap_video.contracts import require_script_inputs
        from app.services.generation.store import Held
        try:
            from app.services.recap_video.workflow import require_script_preflight
            await require_script_preflight(db, payload)
            await require_script_inputs(db, season.series_id, season.league_id, payload, automatic=True)
            return ""
        except Held as exc:
            return exc.code
    if feature == "analyst":
        from app.services.recap_video.readiness import require_readiness
        from app.services.generation.store import Held
        try:
            admitted = await require_readiness(db, season.series_id, payload, league_id=season.league_id, automatic=True)
        except Held as exc:
            return exc.code
        if admitted:
            # Exact admitted identity remains usable at rollover. Permission,
            # feature and actor checks remain at admission/dispatch/publication.
            return ""
    series = await db.get(LeagueSeries, season.series_id)
    if not series.activated_at:
        # The league was never switched on for writing; nothing is automatic.
        return "historical_approval_required"
    current_year = await db.scalar(select(func.max(LeagueSeason.season)).where(
        LeagueSeason.series_id == season.series_id))
    if season.season != current_year or (payload.get("season") and payload["season"] != current_year):
        reason = "historical_approval_required"
    elif (int(payload.get("event_at") or 0) <= series.activated_at
            or (feature != "trade_story" and int(payload.get("week") or 0) <= series.activation_week)):
        reason = "historical_approval_required"
    else:
        reason = automatic_reason(season, feature, payload, now)
    waived = ("historical_approval_required",
              *(("missed_event_approval_required",) if feature == "analyst" else ()))
    if reason in waived and await history_allowed(db, season.series_id, feature, payload, now):
        return ""
    return reason


def _origin(raw, tx, fallback):
    for resolved in raw.get("resolved_trades", []):
        trade = resolved.get("trade", {})
        if str(trade.get("transaction_id")) == str(tx):
            return str(trade.get("league_id") or fallback)
    return fallback


async def import_chain(db, raw, series_id):
    lid = raw["league_id"]
    provider = "yahoo" if ".l." in lid else "sleeper"
    season = (raw.get("league_season_by_id") or {}).get(lid, 0)
    for tx, content in (raw.get("trade_stories") or {}).items():
        await import_artifact(db, series_id=series_id, league_id=lid, feature="trade_story",
            subject=subject_key("trade_story", provider, _origin(raw, tx, lid), tx),
            payload=content, target={"slot": "trade_stories", "key": tx})
    for scope, owners in (raw.get("owner_rating_blurbs") or {}).items():
        for uid, content in owners.items():
            await import_artifact(db, series_id=series_id, league_id=lid, feature="gm_rating_blurb",
                subject=subject_key("gm_rating_blurb", series_id, season, scope, uid),
                payload=content, target={"slot": "owner_rating_blurbs", "scope": scope, "key": uid})
    for uid, content in (raw.get("franchise_blurbs") or {}).items():
        await import_artifact(db, series_id=series_id, league_id=lid, feature="franchise_blurb",
            subject=subject_key("franchise_blurb", series_id, season, uid),
            payload=content, target={"slot": "franchise_blurbs", "key": uid})


async def collect(db, entry, cache_dir):
    season = await register_entry(db, entry, verified=True)
    sid = season.series_id
    # Read prose even when the disposable chain schema is obsolete.
    path = Path(cache_dir) / f"chain_{entry.league_id}.json"
    if path.exists():
        raw = json.loads(path.read_text())
        if raw.get("league_id") != entry.league_id:
            raise ValueError("Legacy chain identity mismatch; refusing prose import")
        await import_chain(db, raw, sid)
    for candidate in entry.generation_inputs:
        feature, payload = candidate["feature"], candidate["payload"]
        subject = subject_key(feature, *(
            candidate["identity"] if feature == "trade_story" else [sid, *candidate["identity"]]))
        row = await observe(db, series_id=sid, league_id=entry.league_id, feature=feature,
            subject=subject, event=candidate["event"], payload=payload)
        if not supports_feature(entry.capabilities, season.provider, feature):
            row.hold = "feature_unsupported"
    await collect_analyst(db, entry.league_id, sid, cache_dir)
    await overlay(db, entry, sid)
    return sid


async def collect_analyst(db, league_id, series_id, cache_dir):
    from app.services.analyst_store import AnalystEdition, AnalystStore
    store = AnalystStore(cache_dir)
    root = store.league_dir(league_id)
    if not root.exists():
        return
    # Originals and every revision remain separately addressable.
    paths = [*root.glob("*.json"), *root.glob("revisions/*/*.json")]
    editions = []
    for path in sorted(paths):
        raw = json.loads(path.read_text())
        if not {"season", "week", "markdown"}.issubset(raw):
            continue
        edition = AnalystEdition.model_validate(raw).model_dump()
        editions.append(edition)
        subject = subject_key("analyst", series_id, edition["season"], edition["week"])
        await import_artifact(db, series_id=series_id, league_id=league_id, feature="analyst",
            subject=subject, payload=edition, target={}, revision=edition["revision"], facts=edition["facts"])
    latest = {}
    for edition in editions:
        key = (edition["season"], edition["week"])
        if key not in latest or edition["revision"] > latest[key]["revision"]:
            latest[key] = edition
    for edition in latest.values():
        if edition["edition_type"] != "results":
            continue
        extra = {}
        from app.services.recap_video.readiness import workflow_enabled, require_readiness, source_ready
        if await workflow_enabled(db, series_id):
            from app.services.generation.recap_models import RecapEpisode, RecapObservation
            from app.services.recap_video.collector import edition_from_snapshot, source_facts
            episode = await db.scalar(select(RecapEpisode).where(RecapEpisode.series_id == series_id,
                RecapEpisode.season == edition["season"], RecapEpisode.week == edition["week"]))
            if episode and (episode.lifecycle == "ready" or episode.hold == "manual_approval_required"):
                observation = await db.get(RecapObservation, episode.latest_observation_id)
                snapshot = json.loads(observation.snapshot_json)
                if source_ready(episode, snapshot):
                    edition = edition_from_snapshot(snapshot, generated_at=episode.admitted_at or episode.observed_at,
                        facts_digest=episode.facts_digest)
                    extra = {"period_id": episode.period_id, "recap_facts_digest": episode.facts_digest,
                             "source_snapshot": source_facts(snapshot)}
        row = await observe(db, series_id=series_id, league_id=league_id, feature="analyst",
            subject=subject_key("analyst", series_id, edition["season"], edition["week"]),
            event=f'{edition["season"]}:week:{edition["week"]:02d}',
            payload={**extra, "facts": edition["facts"], "edition": edition, "week": edition["week"],
                "season": edition["season"], "event_at": int(datetime.fromisoformat(
                    edition["generated_at"]).timestamp())})
        if await workflow_enabled(db, series_id):
            from app.services.generation.store import Held
            try:
                await require_readiness(db, series_id, json.loads(row.payload_json), league_id=league_id)
                if row.hold == "historical_approval_required":
                    row.hold = ""
            except Held as exc:
                row.hold = exc.code
