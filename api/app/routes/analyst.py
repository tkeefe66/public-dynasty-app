import json
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.deps import get_cache_dir
from app.db.session import get_db
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy import select
from app.services.generation.recap_models import RecapEpisode
from app.services.generation.store import Held, resolve_policy
from app.services.recap_video import publication
from app.services.recap_video.text_authority import automatic_withdrawal
from app.services.analyst_store import AnalystSource, AnalystStore

log = logging.getLogger(__name__)
router = APIRouter()


class ArchiveEdition(BaseModel):
    """What a reader needs. The saved evidence packet (``facts``, ``outlook``,
    ``lore``) stays on the server: it is large and no page reads it."""

    season: int
    week: int
    # The NFL weeks one recap covers. A two-week playoff round is one recap,
    # saved under its last week.
    nfl_weeks: list[int]
    playoff_round: int | None = None
    league_name: str
    generated_at: str
    model: str
    edition_type: str = "roast"
    markdown: str
    revision: int = 1
    correction_note: str | None = None
    original_markdown: str | None = None
    sources: list[AnalystSource] = Field(default_factory=list)
    context_note: str | None = None


class PendingWeek(BaseModel):
    """A week the app knows about that has no readable recap, and why."""

    season: int
    week: int
    nfl_weeks: list[int]
    playoff_round: int | None = None
    status: str
    message: str


class AnalystArchive(BaseModel):
    editions: list[ArchiveEdition]
    pending: list[PendingWeek] = Field(default_factory=list)


PENDING_MESSAGES = {
    "settling": "The recap is written after every game in this period is final and the scores have settled.",
    "checking": "This recap is waiting for a check of the league's results.",
    "writing": "This recap is being written and reviewed.",
    "paused": "Recap writing is paused for this league.",
    "none": "No recap has been written for this week.",
}
SETTLING = {"release_not_due", "facts_unstable", "games_unresolved", "schedule_incomplete",
            "round_incomplete", "round_unresolved"}


def _covered(week, weeks, round_no):
    weeks = [w for w in weeks if type(w) is int] if isinstance(weeks, list) else []
    return {"nfl_weeks": weeks or [week], "playoff_round": round_no if type(round_no) is int else None}


def _with_period(edition):
    facts = edition.get("facts") or {}
    source = facts.get("source_snapshot") or {}
    return {**edition, **_covered(edition["week"], source.get("nfl_weeks"), source.get("round"))}


def _pending_status(episode, paused):
    if episode.hold in SETTLING or episode.lifecycle == "observing":
        return "settling"
    if paused:
        return "paused"
    return "checking" if episode.hold else "writing"


async def _pending(db, league_id, visible):
    """Known weeks without a readable recap. Private hold codes stay private."""
    episodes = (await db.scalars(select(RecapEpisode).where(RecapEpisode.league_id == league_id))).all()
    if not episodes:
        return []
    policy = await resolve_policy(db, episodes[0].series_id)
    feature = policy["policy"]["features"].get("analyst") or {}
    paused = bool(policy["blocked_by"] or policy["policy"].get("paused")
                  or feature.get("paused") or feature.get("mode") == "disabled")
    readable = {(e["season"], e["week"]) for e in visible}
    known = {(e["season"], w) for e in visible for w in _with_period(e)["nfl_weeks"]}
    rows = []
    for episode in episodes:
        period = _covered(episode.week, json.loads(episode.nfl_weeks_json or "[]"), episode.round)
        known.update((episode.season, w) for w in period["nfl_weeks"])
        if (episode.season, episode.week) not in readable:
            status = _pending_status(episode, paused)
            rows.append({"season": episode.season, "week": episode.week, **period,
                         "status": status, "message": PENDING_MESSAGES[status]})
    # A hole between two known weeks would otherwise read as a week that never
    # happened. Weeks outside the known range say nothing: the season may be over.
    for season in {s for s, _ in known}:
        weeks = {w for s, w in known if s == season}
        rows += [{"season": season, "week": w, **_covered(w, None, None),
                  "status": "none", "message": PENDING_MESSAGES["none"]}
                 for w in range(min(weeks), max(weeks)) if w not in weeks]
    return sorted(rows, key=lambda r: (r["season"], r["week"]), reverse=True)


@router.get("/api/league/{league_id}/analyst", response_model=AnalystArchive)
async def analyst_archive(league_id: str, db=Depends(get_db)):
    pending = []
    try:
        editions = AnalystStore(get_cache_dir()).published_editions(league_id)
        if publication.mode() == 'database':
            await publication.serving_gate(db)
            visible = []
            for edition in editions:
                row = await publication.edition_row(db, league_id, edition['season'], edition['week'])
                # A saved recap stays readable. Only the owner taking it down,
                # or a damaged restore, hides one: never a change in the data.
                if row and not await automatic_withdrawal(db, row):
                    continue
                visible.append(edition)
            editions = visible
            try:
                # The page leaves out the retired results-only editions, so a
                # week that has nothing else still needs its reason.
                pending = await _pending(db, league_id, [
                    e for e in editions if e.get("edition_type") != "results"])
            except Exception:
                # An explanation must never take the readable recaps down with it.
                log.exception("Recap week status could not be read league=%s", league_id)
        return {"editions": [_with_period(e) for e in editions], "pending": pending}
    except (OSError, ValueError, Held, SQLAlchemyError) as exc:
        raise HTTPException(503, "The Analyst archive could not be read. Please retry; saved editions have not been changed.") from exc
