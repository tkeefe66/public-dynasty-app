"""Observe free snapshots. Only semantic events can authorize managed work."""
import json
from calendar import monthrange
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, select

from app.services.generation.artifacts import import_artifact, overlay, subject_key
from app.services.generation.models import (
    GenerationCandidate,
    LeagueSeason,
    LeagueSeries,
    stamp,
)
from app.services.generation.policy import supports_feature
from app.services.generation.registry import register_entry
from app.services.generation.store import digest, dump, lock_control


# Older content is written too, inside the monthly limit. This share of the
# limit is kept from it for new games and trades: (on the first day of the
# month, at least). It shrinks with the days left, because what is unspent on
# the last day helps nobody. Recaps may go furthest, then videos, then the rest.
KEEP_FREE = {"analyst": (0.25, 0.10), "recap_video": (0.35, 0.15), "trade_story": (0.50, 0.20),
             "gm_rating_blurb": (0.50, 0.20), "franchise_blurb": (0.50, 0.20)}
_history_memo: dict = {}


def kept_free(feature, now) -> float:
    day = datetime.fromtimestamp(now, timezone.utc)
    days = monthrange(day.year, day.month)[1]
    first, least = KEEP_FREE[feature]
    return max(least, first * (days - day.day + 1) / days)


async def history_auto(db, feature, now=None) -> bool:
    """True while older content of this kind may be written.

    It stops once the share of the monthly limit kept for new content is all
    that is left. With no limit set nothing would bound it, so it waits.
    """
    if feature not in KEEP_FREE:
        return False
    now = stamp() if now is None else now
    if _history_memo.get("until", 0) <= now or _history_memo.get("db") != id(db.bind):
        from app.services.generation.recap_budget import _app_balance, _obligations
        app = await _app_balance(db, await _obligations(db), now)
        _history_memo.update(until=now + 30, db=id(db.bind), cap=app["month_microusd"],
                             left=app["balance"]["remaining_microusd"])
    cap, left = _history_memo["cap"], _history_memo["left"]
    return bool(cap) and left is not None and left > cap * kept_free(feature, now)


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
    season = await db.get(LeagueSeason, league_id)
    row.hold = await waiting_reason(db, series, season, feature, payload)
    if not row.hold:
        row.eligible_at = stamp()
    await db.flush()
    return row


async def newest_week(db, season) -> int:
    """The latest week whose recap this league already started, or its latest
    regular week. LeagueSeason.latest_week never moves in the playoffs, so
    without the recaps every playoff week would count as old, or as new."""
    from app.services.generation.recap_models import RecapEpisode
    started = await db.scalar(select(func.max(RecapEpisode.week)).where(
        RecapEpisode.series_id == season.series_id, RecapEpisode.season == season.season,
        RecapEpisode.admitted_at > 0))
    return max(season.latest_week or 0, started or 0)


def is_new(newest, season, feature, payload, now) -> bool:
    """This week's recap, a trade from the last seven days, a current blurb.

    Anything else is older content, which is written too, but only from the
    share of the monthly limit that new content does not need.
    """
    scope = payload.get("target", {}).get("scope")
    if scope and scope not in ("all", str(season.season)):
        return False
    if feature != "analyst" and payload.get("phase") not in (None, "regular"):
        return False
    if payload.get("season") not in (None, season.season):
        return False
    if feature == "trade_story":
        return int(payload.get("event_at") or 0) >= now - 7 * 86400
    if feature == "analyst":
        return bool(newest) and int(payload.get("week") or 0) >= newest
    return bool(newest) and payload.get("week") == newest


async def waiting_reason(db, series, season, feature, payload, now=None) -> str:
    """Why this content is not written yet, or "" when nothing holds it.

    There are no approvals. Three things make content wait: its league is not
    set up, its season is over (recaps and videos only), or the share of the
    monthly limit kept for new content is all that is left.
    """
    now = stamp() if now is None else now
    if not series.activated_at or not season:
        return "league_not_ready"
    current = await db.scalar(select(func.max(LeagueSeason.season)).where(
        LeagueSeason.series_id == series.id))
    if feature in ("analyst", "recap_video") and payload.get("season") != current:
        return "past_season"
    if feature == "recap_video":
        from app.services.recap_video.video_scope import whole_season
        if int(payload.get("week") or 0) >= await newest_week(db, season):
            return ""
        if not await whole_season(db, series.id, payload):
            return "past_week"
        return "" if await history_auto(db, feature, now) else "monthly_limit_reserved"
    if season.season == current and is_new(
            await newest_week(db, season) if feature == "analyst" else season.latest_week,
            season, feature, payload, now):
        return ""
    return "" if await history_auto(db, feature, now) else "monthly_limit_reserved"


async def automatic_eligibility(db, season, feature, payload, now, *, started=False):
    if feature == "recap_video":
        from app.services.recap_video.contracts import require_script_inputs
        from app.services.generation.store import Held
        try:
            from app.services.recap_video.workflow import require_script_preflight
            await require_script_preflight(db, payload)
            await require_script_inputs(db, season.series_id, season.league_id, payload, automatic=True)
        except Held as exc:
            return exc.code
        if started:
            return ""  # Never stop a script halfway to save room.
    if feature == "analyst":
        from app.services.recap_video.readiness import require_readiness
        from app.services.generation.store import Held
        try:
            await require_readiness(db, season.series_id, payload, league_id=season.league_id, automatic=True)
        except Held as exc:
            return exc.code
    return await waiting_reason(db, await db.get(LeagueSeries, season.series_id), season, feature, payload, now)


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
            if episode and (episode.admitted_at or episode.lifecycle == "ready"):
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
            except Held as exc:
                row.hold = exc.code
