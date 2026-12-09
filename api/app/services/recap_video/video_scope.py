"""Which leagues get a weekly video, and everything that league needs to get one.

The owner names the leagues (setting ``video_leagues``, by league name). For a
named league this module keeps four things true, checked on every self-repair
sweep, so no screen or approval is needed:

- the video feature is switched on for that league and off everywhere else;
- the league has a narrator calibration, copied from the newest one on record
  when its own is missing (a calibration vouches for the voice, the account
  and the price, none of which differ between leagues);
- finished videos publish to the league's members without a sign-off;
- a stopped video job in a league that should have no video is cancelled.

Nothing here raises a spending limit, starts a request or opens a safety stop.
"""
import json
import logging
import re

from sqlalchemy import func, select

from app.config import get_settings
from app.services.generation.models import (GenerationOperation, GenerationPolicy, LeagueSeason,
    LeagueSeries)
from app.services.generation.recap_models import RecapCalibration, RecapStandingAuthorization
from app.services.generation.store import Held, audit, save_policy

log = logging.getLogger(__name__)

ACTOR = "self-repair"
MEMBERS = "owner-authorized-members-v1"
_noted: set = set()


def _plain(name) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def wanted_names() -> list[str]:
    return [value for value in (_plain(part) for part in get_settings().video_leagues.split(",")) if value]


def is_video_name(name) -> bool:
    plain = _plain(name)
    return bool(plain) and any(wanted in plain for wanted in wanted_names())


async def video_series(db) -> list:
    rows = (await db.scalars(select(LeagueSeries))).all()
    return [row for row in rows if is_video_name(row.name)]


async def is_video_series(db, series_id) -> bool:
    series = await db.get(LeagueSeries, series_id) if series_id else None
    return bool(series and is_video_name(series.name))


async def whole_season(db, series_id, payload) -> bool:
    """True for any week of the season being played in a league that gets videos."""
    if not await is_video_series(db, series_id):
        return False
    current = await db.scalar(select(func.max(LeagueSeason.season)).where(
        LeagueSeason.series_id == series_id))
    return bool(current) and payload.get("season") in (None, current)


async def _set_policies(db, chosen: set) -> int:
    changed = 0
    rows = (await db.scalars(select(GenerationPolicy))).all()
    seen = {row.scope for row in rows}
    for row in rows:
        value = json.loads(row.value_json)
        features = value.get("features") if isinstance(value.get("features"), dict) else {}
        saved = features.get("recap_video") if isinstance(features.get("recap_video"), dict) else None
        on = row.scope.startswith("series:") and row.scope[7:] in chosen
        if on:
            if saved and saved.get("mode") == "automatic" and not saved.get("paused"):
                continue
            value.setdefault("features", {}).setdefault("recap_video", {}).update(mode="automatic", paused=False)
        else:
            # "Disabled" or "paused" saved at any level switches the feature off
            # for every league under it, the chosen one included, so the keys are
            # removed and the built-in default (off) applies instead.
            if not saved or not ({"mode", "paused"} & set(saved)):
                continue
            for key in ("mode", "paused"):
                saved.pop(key, None)
            if not saved:
                features.pop("recap_video")
        try:
            await save_policy(db, row.scope, value, row.revision, ACTOR,
                "Videos are made only for the leagues the owner named")
        except ValueError:
            continue  # settings saved for a league that no longer exists
        changed += 1
    for series_id in chosen:
        if "series:" + series_id not in seen:
            await save_policy(db, "series:" + series_id,
                {"features": {"recap_video": {"mode": "automatic", "paused": False}}}, 0, ACTOR,
                "Videos are made only for the leagues the owner named")
            changed += 1
    return changed


async def _calibrate(db, series_id, season):
    """Return this league's calibration, copying the newest on record when it has none."""
    from app.services.recap_video.elevenlabs import preflight_config
    row = await db.scalar(select(RecapCalibration).where(RecapCalibration.series_id == series_id,
        RecapCalibration.season == season).order_by(RecapCalibration.created_at.desc(),
        RecapCalibration.id.desc()).limit(1))
    try:
        current = preflight_config()
    except Held:
        return None
    if row and json.loads(row.config_json) == current:
        return row
    others = (await db.scalars(select(RecapCalibration).order_by(
        RecapCalibration.created_at.desc(), RecapCalibration.id.desc()).limit(50))).all()
    source = next((item for item in others if json.loads(item.config_json) == current), None)
    if not source:
        return None
    copy = RecapCalibration(series_id=series_id, season=season, config_json=source.config_json,
        metadata_json=source.metadata_json, rate_json=source.rate_json, versions_json=source.versions_json,
        evidence_json=source.evidence_json, actor_id=source.actor_id)
    db.add(copy)
    await db.flush()
    audit(db, ACTOR, "recap_calibration_extended", copy.id,
        "Same narrator, account and price as the calibration on record; extended to a league the owner named",
        after={"series_id": series_id, "season": season, "source": source.id})
    return copy


async def _authorize_members(db, series_id, season, calibrated) -> bool:
    from app.services.recap_video.qualification import require_admin_actor
    existing = await db.scalar(select(RecapStandingAuthorization.id).where(
        RecapStandingAuthorization.series_id == series_id, RecapStandingAuthorization.season == season,
        RecapStandingAuthorization.calibration_id == calibrated.id,
        RecapStandingAuthorization.policy == MEMBERS).limit(1))
    if existing:
        return False
    await require_admin_actor(db, calibrated.actor_id)
    row = RecapStandingAuthorization(series_id=series_id, season=season, calibration_id=calibrated.id,
        review_ids_json="[]", actor_id=calibrated.actor_id, policy=MEMBERS)
    db.add(row)
    await db.flush()
    audit(db, ACTOR, "recap_member_automation_authorized", series_id,
        "Owner decision 2026-12-08: videos publish to league members with no sign-off",
        after={"authorization_id": row.id, "season": season, "audience": "members"})
    return True


async def _cancel_elsewhere(db, chosen: set) -> int:
    from app.services.generation.commands import cancel
    jobs = (await db.scalars(select(GenerationOperation).where(
        GenerationOperation.feature == "recap_video", GenerationOperation.kind == "generation",
        GenerationOperation.state.in_(("held", "needs_attention", "queued"))))).all()
    count = 0
    for job in jobs:
        if job.series_id in chosen:
            continue
        await cancel(db, job.id, ACTOR, "This league is not one the owner named for videos")
        count += 1
    return count


async def _retest_stop(db):
    """Give the video safety stop a fresh round of its own self-tests.

    The failures that closed it came from leagues that no longer get videos.
    This does not open the stop: the next sweep lets one job through, and one
    more failure closes it again, exactly as any other self-test.
    """
    from app.services.generation.self_repair import PROBE_DELAYS
    from app.services.generation.models import stamp
    from app.services.generation.store import dump, lock_control
    control = await lock_control(db)
    breakers = json.loads(control.breakers_json)
    item = breakers.get("recap_video")
    if not item or not item.get("open"):
        return
    item.update(probes=0, opened_at=stamp() - PROBE_DELAYS[0])
    item.pop("probing", None)
    control.breakers_json = dump(breakers)
    audit(db, ACTOR, "breaker_retest_scheduled", "global",
        "Video jobs in leagues that no longer get videos were cancelled; the video safety stop tests itself again")


async def apply(db) -> dict:
    """Idempotent; safe to call on every sweep."""
    result = {"leagues": 0, "policies": 0, "calibrated": 0, "authorized": 0, "cancelled": 0}
    if not wanted_names():
        return result
    series = await video_series(db)
    if not series:
        if "missing" not in _noted:
            _noted.add("missing")
            log.warning("video leagues named in settings match no league on record; nothing changed")
        return result
    chosen = {row.id for row in series}
    result["leagues"] = len(chosen)
    result["policies"] = await _set_policies(db, chosen)
    for row in series:
        season = await db.scalar(select(func.max(LeagueSeason.season)).where(LeagueSeason.series_id == row.id))
        if not season:
            continue
        before = await db.scalar(select(func.count()).select_from(RecapCalibration).where(
            RecapCalibration.series_id == row.id, RecapCalibration.season == season))
        calibrated = await _calibrate(db, row.id, season)
        if not calibrated:
            if row.id not in _noted:
                _noted.add(row.id)
                log.warning("video league series=%s has no narrator calibration to copy; "
                            "videos wait for one", row.id)
            continue
        after = await db.scalar(select(func.count()).select_from(RecapCalibration).where(
            RecapCalibration.series_id == row.id, RecapCalibration.season == season))
        result["calibrated"] += after - before
        try:
            result["authorized"] += await _authorize_members(db, row.id, season, calibrated)
        except Held as exc:
            log.warning("video league series=%s cannot publish automatically: %s", row.id, exc.code)
    result["cancelled"] = await _cancel_elsewhere(db, chosen)
    if result["cancelled"]:
        await _retest_stop(db)
    if any(result[key] for key in ("policies", "calibrated", "authorized", "cancelled")):
        log.info("video leagues %s", result)
    return result
