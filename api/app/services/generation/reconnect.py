"""Yahoo leagues nobody can read any more, and why.

A Yahoo league is readable only through a member's own Yahoo sign-in. That
sign-in is meant to last: the app renews it by itself. It is lost when Yahoo
refuses the renewal (a changed password, access removed in Yahoo's settings) or
stops listing the league for that member. When no member is left with a working
sign-in the league's imports and writing wait, and only a member signing in to
Yahoo again fixes it. Everything else keeps running, and the pages keep showing
the last saved data.
"""
from sqlalchemy import func, select

from app.db.models import LeagueMembership, User, YahooConnection, YahooLeagueGrant
from app.services.generation.models import GenerationOperation

REASONS = {
    "never": "has not connected Yahoo",
    "refused": "Yahoo refused the saved sign-in",
    "unlisted": "is connected, but this league is not on their Yahoo list; they should open Add a league",
}


async def link_state(db, user_id: str, league_id: str) -> tuple[str, str]:
    """Return (ok|never|refused|unlisted, the connection's current generation)."""
    connection = await db.get(YahooConnection, user_id)
    if not connection:
        return "never", ""
    if connection.status != "connected":
        return "refused", connection.generation
    grant = await db.get(YahooLeagueGrant, (user_id, league_id))
    if not grant or grant.generation != connection.generation:
        return "unlisted", connection.generation
    return "ok", connection.generation


async def job_link(db, job) -> str:
    """ok, rebind (same member signed in again) or lost, for one saved job."""
    if ".l." not in job.league_id:
        return "ok"
    state, generation = await link_state(db, job.actor_id, job.league_id)
    if state != "ok":
        return "lost"
    return "ok" if generation == job.connection_generation else "rebind"


async def needs_reconnect(db, user, league_ids) -> set[str]:
    """The Yahoo leagues among these that this person should sign in again for.

    A league nobody can read, or, for the app owner, one their own sign-in no
    longer covers: automatic writing runs under the owner's sign-in only.
    """
    yahoo = [key for key in league_ids if ".l." in key]
    if not yahoo:
        return set()
    out = {row["league_id"] for row in await leagues_needing_reconnect(db)} & set(yahoo)
    if user.is_admin:
        for key in yahoo:
            if (await link_state(db, user.id, key))[0] != "ok":
                out.add(key)
    return out


async def leagues_needing_reconnect(db) -> list[dict]:
    rows = (await db.execute(select(LeagueMembership, User).join(
        User, User.id == LeagueMembership.user_id).where(
            LeagueMembership.league_id.like("%.l.%")).order_by(
                LeagueMembership.league_id, LeagueMembership.added_at))).all()
    leagues: dict[str, dict] = {}
    for member, user in rows:
        item = leagues.setdefault(member.league_id, {"league_id": member.league_id,
            "name": None, "members": [], "linked": False})
        item["name"] = item["name"] or member.league_name
        state, _ = await link_state(db, user.id, member.league_id)
        if state == "ok":
            item["linked"] = True
        else:
            item["members"].append({"name": user.name or user.email, "reason": REASONS[state]})
    waiting = dict((await db.execute(select(GenerationOperation.league_id, func.count()).where(
        GenerationOperation.state.in_(("held", "needs_attention")),
        GenerationOperation.league_id.in_(list(leagues) or [""]))
        .group_by(GenerationOperation.league_id))).all())
    return [{"league_id": key, "name": item["name"], "members": item["members"],
             "waiting_jobs": waiting.get(key, 0)}
            for key, item in leagues.items() if not item["linked"]]
