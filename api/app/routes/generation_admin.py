"""The owner's admin page for writing: on or off, what failed, try again."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.auth.deps import require_admin
from app.config import get_settings
from app.db.session import get_db
from app.services.generation import controls
from app.services.generation.league_names import attach_league_names
from app.services.generation.models import GenerationControl, GenerationOperation, stamp
from app.services.generation.store import Conflict, Held, resolve_policy

router = APIRouter(prefix="/api/admin/generation", dependencies=[Depends(require_admin)])
DB = Annotated[object, Depends(get_db)]
Owner = Annotated[object, Depends(require_admin)]

CANNOT_START = {
    "execution_epoch_missing": "The server is missing the setting that allows writing (TRADE_GRADER_GENERATION_EXECUTION_EPOCH).",
    "fresh_execution_epoch_required": "The database was restored. Set a new TRADE_GRADER_GENERATION_EXECUTION_EPOCH first.",
}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Writing(Strict):
    on: bool


class TryAgain(Strict):
    id: str = Field(min_length=1, max_length=64)


class Failure(BaseModel):
    id: str
    league_id: str
    league_name: str | None = None
    feature: str
    about: str
    cause: str
    since: int
    automatic: bool  # the app keeps trying this by itself


class Reconnect(BaseModel):
    league_id: str
    name: str | None = None
    members: list[dict] = []


class Status(BaseModel):
    writing_on: bool
    server_paused: bool  # A server setting has switched writing off; the page cannot undo it.
    working: int
    waiting_for_limit: int
    service_retry_at: int  # The writing service refused us; when it is asked again.
    failed: list[Failure]
    reconnect: list[Reconnect]
    checked_at: int


async def execute(command):
    try:
        return await command
    except (Conflict, Held) as exc:
        raise HTTPException(409, CANNOT_START.get(getattr(exc, "code", ""), str(exc))) from exc


@router.get("", response_model=Status)
async def overview(db: DB):
    from app.services.generation import self_repair
    from app.services.generation.provider_control import account_alias
    from app.services.generation.recap_models import ProviderAccountControl
    from app.services.generation.reconnect import leagues_needing_reconnect
    settings = get_settings()
    control = await db.get(GenerationControl, "global")
    policy = await resolve_policy(db)
    states = dict((await db.execute(select(GenerationOperation.state, func.count()).group_by(
        GenerationOperation.state))).all())
    limited = await db.scalar(select(func.count()).select_from(GenerationOperation).where(
        GenerationOperation.state == "held", GenerationOperation.reason.in_(self_repair.LIMIT_REASONS)))
    account = await db.get(ProviderAccountControl, ("anthropic", account_alias("anthropic")))
    cooldown = account.cooldown_until if account else 0
    failed = await self_repair.failures(db)
    await attach_league_names(db, failed)
    return {
        "writing_on": bool(control and not policy["blocked_by"]),
        "server_paused": bool(settings.generation_emergency_pause or not settings.generation_execution_epoch),
        "working": states.get("queued", 0) + states.get("running", 0),
        "waiting_for_limit": limited,
        "service_retry_at": cooldown if cooldown > stamp() else 0,
        "failed": failed,
        "reconnect": await leagues_needing_reconnect(db),
        "checked_at": self_repair.STATUS.get("checked_at", 0),
    }


@router.post("/writing", response_model=Status)
async def writing(body: Writing, db: DB, owner: Owner):
    await execute(controls.set_writing(db, body.on, owner.id))
    return await overview(db)


@router.post("/try-again")
async def try_again(body: TryAgain, db: DB, owner: Owner):
    return await execute(controls.try_again(db, body.id, owner.id))
