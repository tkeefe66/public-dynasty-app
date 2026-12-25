"""Provider-confirmed league continuity; names never establish identity."""
import json

from sqlalchemy import select

from app.services.generation.models import (
    LeagueSeason,
    LeagueSeries,
    stamp,
)
from app.services.generation.policy import paid_capabilities
from app.services.generation.store import audit, dump, lock_control


def _owner_confirmation(row, evidence):
    value = evidence.get("owner_format_confirmation")
    if (isinstance(value, dict) and value.get("league_id") == row.league_id
            and value.get("provider_key") == row.provider_key and value.get("season") == row.season
            and value.get("format") in ("keeper", "redraft") and value.get("actor_id")
            and value.get("status") in ("confirmed", "conflict")
            and type(value.get("confirmed_at")) is int and value["confirmed_at"] > 0):
        return value
    return None


def _yahoo_identity_evidence(row, evidence):
    chain = evidence.get("chain")
    return (row.provider == "yahoo" and ".l." in row.league_id
            and row.provider_key == row.league_id and row.season > 0
            and evidence.get("source") == "provider_history"
            and not evidence.get("identity_conflict")
            and isinstance(chain, list) and row.league_id in chain
            and all(isinstance(key, str) and ".l." in key for key in chain))


def _confirmed_capabilities(caps, format):
    # Only format and its derived continuity change. Observed picks/history remain provider facts.
    return {**caps, "format": format, "roster_continuity": format == "keeper"}


async def register_entry(db, entry, *, verified: bool = False) -> LeagueSeason:
    await lock_control(db)
    chain = entry.chain or [{"league_id": entry.league_id,
                             "season": entry.league_season_by_id.get(entry.league_id, 0)}]
    provider = "yahoo" if ".l." in entry.league_id else "sleeper"
    # Only an actual provider history walk can link season records.
    ids = [str(row["league_id"]) for row in chain] if verified else [entry.league_id]
    if any((".l." in lid) != (provider == "yahoo") for lid in ids):
        raise ValueError("Provider history contains a foreign league identity")
    prior = list((await db.scalars(select(LeagueSeason).where(
        LeagueSeason.league_id.in_(ids)))).all())
    series_ids = {row.series_id for row in prior}
    current = next((row for row in prior if row.league_id == entry.league_id), None)
    if len(series_ids) > 1:
        for sid in series_ids:
            series = await db.get(LeagueSeries, sid)
            series.hold = "identity_conflict"
        if current:
            return current
        raise ValueError("Season mapping conflicts; owner must review existing series")
    series = await db.get(LeagueSeries, next(iter(series_ids))) if series_ids else None
    caps = paid_capabilities(entry.capabilities)
    if series is None:
        series = LeagueSeries(name=entry.league_name_by_id.get(entry.league_id, ""),
                              profile=caps["format"] if caps else "")
        db.add(series)
        await db.flush()
    by_id = {row.league_id: row for row in prior}
    for raw in chain:
        lid = str(raw["league_id"])
        if lid not in ids:
            continue
        row = by_id.get(lid)
        if row is None:
            row = LeagueSeason(league_id=lid, provider=provider, provider_key=lid,
                               series_id=series.id, season=int(raw.get("season") or 0))
            db.add(row)
        if lid == entry.league_id:
            previous_evidence = json.loads(row.evidence_json or "{}")
            confirmation = _owner_confirmation(row, previous_evidence)
            row.capabilities_json = dump(caps or {})
            # A league whose format its provider does not state still gets its
            # writing; whether the format was stated is recorded beside it.
            evidence = verified and bool(caps)
            stated = evidence and bool(raw.get("format_verified", False))
            row.verified_at = stamp() if evidence else 0
            details = {"source": "provider_history" if verified else "legacy_cache",
                       "chain": ids, "format_verified": bool(stated)}
            if previous_evidence.get("identity_conflict"):
                details["identity_conflict"] = previous_evidence["identity_conflict"]
            if provider == "yahoo" and verified and int(raw.get("season") or 0) != row.season:
                details["identity_conflict"] = "provider_season_changed"
                if series.hold in ("", "activation_required"):
                    series.hold = "identity_conflict"
                if not previous_evidence.get("identity_conflict"):
                    series.revision += 1
                    audit(db, "provider", "season_identity_conflicted", lid,
                        "Yahoo returned a different season for the same provider key",
                        after={"stored_season": row.season, "provider_season": raw.get("season")})
            if confirmation:
                # What the provider states wins; the owner's answer fills a gap.
                if evidence and not stated and _yahoo_identity_evidence(row, details):
                    row.capabilities_json = dump(_confirmed_capabilities(caps, confirmation["format"]))
                details["owner_format_confirmation"] = confirmation
            if details.get("identity_conflict"):
                row.verified_at = 0
            if series.hold == "format_conflict":
                series.hold = ""
            row.evidence_json = dump(details)
            period = getattr(entry, "generation_period", {}) or {}
            row.latest_week = int(period.get("week") or 0) if period.get("season") == row.season else 0
            current = row
    await db.flush()
    if current is None:
        raise ValueError("Current season missing from provider history")
    return current


async def activate_verified(db) -> list[str]:
    """Switch on every league whose data has been read and that has a member.

    A league held for a conflict, retired, or not yet read is left alone."""
    from app.db.models import LeagueMembership
    done = []
    rows = (await db.scalars(select(LeagueSeries).where(
        LeagueSeries.lifecycle == "pending_verification",
        LeagueSeries.hold.in_(("", "activation_required"))))).all()
    for series in rows:
        current = await db.scalar(select(LeagueSeason).where(LeagueSeason.series_id == series.id)
            .order_by(LeagueSeason.season.desc()).limit(1))
        caps = paid_capabilities(json.loads(current.capabilities_json)) if current else None
        if not current or not current.verified_at or not caps or not await db.scalar(
                select(LeagueMembership.id).where(LeagueMembership.league_id == current.league_id).limit(1)):
            continue
        before = {"lifecycle": series.lifecycle, "profile": series.profile, "hold": series.hold}
        series.lifecycle, series.hold = "active", ""
        series.profile = series.profile or caps["format"]
        series.revision += 1
        series.activated_at, series.activation_week = stamp(), current.latest_week
        audit(db, "self-repair", "series_activated", series.id,
              "Verified league with a member switched on without waiting for the owner", before,
              {"lifecycle": "active", "profile": series.profile, "hold": ""})
        done.append(series.id)
    return done
