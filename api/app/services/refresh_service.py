"""Shared refresh path for both the manual /refresh route and the scheduler.

`refresh_league` is the single place that runs the grader and writes the cache,
so manual (SSE) and scheduled (background) refresh share one code path.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path

from app.config import get_settings
from app.services.chain_cache import ChainCache, ChainCacheEntry
from app.services.franchise_redesign import model_for
from app.services.grader import GraderService
from app.services.leaderboard import all_time_ratings, compute_season_ratings
from app.services.platform_client import connected_client
from app.services.rating_snapshot_store import RatingSnapshotStore

log = logging.getLogger(__name__)


async def _noop_progress(stage: str, message: str, **extra) -> None:
    return None


async def _snapshot_ratings(
    client, league_id: str, entry: ChainCacheEntry, cache_dir: Path
) -> None:
    """Persist the all-time GM ratings under the current NFL week (▲▼ trend).

    Best-effort: any failure (no get_nfl_state, network error, empty state)
    logs and is swallowed so refresh never fails on snapshotting."""
    try:
        get_state = getattr(client, "get_nfl_state", None)
        if get_state is None:
            return
        state = await get_state()
        season = state.get("season")
        week = state.get("week")
        if season is None or week is None:
            return
        week_key = f"{int(season):04d}-{int(week):02d}"
        ratings = all_time_ratings(entry)
        if not ratings:
            return
        RatingSnapshotStore(cache_dir=cache_dir).write(
            league_id, week_key, ratings, model=model_for(entry),
            owner_identity_version=entry.owner_identity_version,
        )
        log.info("snapshotted GM ratings for league %s @ %s", league_id, week_key)
    except Exception:
        log.exception("rating snapshot skipped for league %s", league_id)


def month_to_date_spend(cache_dir: Path) -> float:
    """Sum of LLM cost_usd recorded so far this calendar month (UTC)."""
    from sleeper_dynasty.llm.cost_store import LlmCostStore

    now = datetime.now(tz=timezone.utc)
    prefix = f"{now.year:04d}-{now.month:02d}"
    total = 0.0
    for r in LlmCostStore(cache_dir).read_all():
        if str(r.get("ts", ""))[:7] == prefix:
            total += float(r.get("cost_usd", 0) or 0)
    return round(total, 6)


async def _effective_budget() -> float:
    """Owner-editable budget from the DB, falling back to the env default.
    Best-effort: any DB issue (e.g. table missing in a bare test env) falls
    back to the env value."""
    try:
        from app.db.engine import session_scope
        from app.repositories.app_settings import get_monthly_budget

        async with session_scope() as db:
            return await get_monthly_budget(db)
    except Exception:
        return get_settings().llm_monthly_budget_usd


async def _llm_over_budget(cache_dir: Path) -> bool:
    """True when this month's LLM spend has reached the effective budget."""
    budget = await _effective_budget()
    if not budget or budget <= 0:
        return False
    spent = month_to_date_spend(cache_dir)
    if spent >= budget:
        log.warning(
            "LLM monthly budget reached ($%.2f / $%.2f); skipping LLM generation",
            spent, budget,
        )
        return True
    return False


async def _collect_weekly_extras(client, league_id, entry, cache_dir, generation_fence):
    """Player news and recap evidence, after the graded build is already saved.

    These ran inline and unguarded, so a recap source error (one unmapped
    starter, a schedule fetch that timed out, results Yahoo had not finished
    posting) failed the whole data refresh. The build on disk was fine; the job
    parked anyway and the league stopped refreshing. Recap collection has its
    own job (`analyst_refresh`, every 15 minutes) which records and surfaces
    exactly these failures, so here they are logged and the data refresh
    completes. Yahoo throttling still propagates: the worker's same-job backoff
    must stop further reads rather than let the next step hammer the API.
    """
    from sleeper_dynasty.api.yahoo import YahooRateLimitError

    from app.services.generation.store import Conflict, Held
    from app.services.generation.yahoo_backoff import throttle_error

    async def guarded(step, run):
        try:
            await run()
        except (YahooRateLimitError, Conflict, Held):
            # Throttling, a lost lease and a withdrawn authorization are facts
            # about this job, not about the recap. They must stop it.
            raise
        except Exception as exc:
            if throttle_error(exc):
                raise
            log.exception("refresh: %s failed for league %s; graded data is saved "
                          "and the recap job owns this failure", step, league_id)

    async def news():
        from app.services.player_context import collect_player_news
        await collect_player_news(client, league_id, cache_dir)

    async def recap():
        from app.services.analyst import generate_analyst
        options = {"publication_fence": generation_fence} if generation_fence else {}
        await generate_analyst(client, entry, cache_dir, skip_llm=True, **options)

    async def candidates():
        from app.services.generation.models import LeagueSeason
        from app.services.generation.planner import collect_analyst
        async with generation_fence() as db:
            season = await db.get(LeagueSeason, league_id)
            await collect_analyst(db, league_id, season.series_id, cache_dir)

    await guarded("player news", news)
    await guarded("recap collection", recap)
    if generation_fence:
        await guarded("recap candidates", candidates)


async def refresh_league(
    client,
    league_id: str,
    *,
    cache_dir: Path,
    force: bool = False,
    progress_cb=None,
    generation_fence=None,
):
    """Refresh one league: run the grader, write the ChainCache. Returns the entry.

    When the monthly LLM budget is exhausted, the grade still runs but all LLM
    prose is skipped (reusing cached stories/blurbs) — graded data stays free."""
    entry = await GraderService().run(
        client=client, current_league_id=league_id,
        progress_cb=progress_cb or _noop_progress,
        cache_dir=cache_dir, force=force,
        skip_llm=await _llm_over_budget(cache_dir),
    )
    entry.season_ratings = compute_season_ratings(entry)

    if ".l." in league_id:
        from app.services.owner_identity_store import OwnerIdentityStore
        if OwnerIdentityStore(cache_dir).read(league_id).version != entry.owner_identity_version:
            raise ValueError("Owner links changed during refresh. Retry to rebuild with the current links.")

    if generation_fence:
        from app.services.generation.planner import collect
        async with generation_fence() as db:
            await collect(db, entry, cache_dir)
            ChainCache(cache_dir=cache_dir).write(league_id, entry)
    else:
        ChainCache(cache_dir=cache_dir).write(league_id, entry)
    log.info("refresh complete for %s (%d trades)",
             league_id, len(entry.resolved_trades or []))
    await _snapshot_ratings(client, league_id, entry, cache_dir)
    await _collect_weekly_extras(client, league_id, entry, cache_dir, generation_fence)
    return entry


def known_league_ids(cache_dir: Path) -> list[str]:
    """League ids for every `chain_<id>.json` already in the cache dir."""
    out: list[str] = []
    for p in sorted(Path(cache_dir).glob("chain_*.json")):
        out.append(p.name[len("chain_"):-len(".json")])
    return out


async def refresh_all_known(
    cache_dir: Path,
    *,
    _refresh_league=refresh_league,
    _client_factory=None,
) -> None:
    """Refresh every known league, isolating per-league failures."""
    ids = known_league_ids(cache_dir)
    await _refresh_ids(ids, cache_dir, _refresh_league, _client_factory)


async def _refresh_ids(ids, cache_dir, refresh_fn, client_factory):
    for lid in ids:
        client = None
        try:
            client = client_factory() if client_factory else await connected_client(lid)
            await refresh_fn(client, lid, cache_dir=cache_dir, force=False)
            log.info("auto-refresh: refreshed league %s", lid)
        except Exception:
            log.exception("auto-refresh: league %s failed", lid)
        finally:
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    log.exception("auto-refresh: client cleanup failed for league %s", lid)


async def _member_league_ids() -> list[str]:
    """League ids with at least one member, from the identity DB."""
    from app.db.engine import session_scope
    from app.repositories import memberships

    async with session_scope() as db:
        return await memberships.league_ids_with_members(db)


async def refresh_all_members(
    cache_dir: Path,
    *,
    _refresh_league=refresh_league,
    _client_factory=None,
    _ids_provider=_member_league_ids,
) -> None:
    """Refresh every league that has ≥1 member, isolating per-league failures.

    This is the production scheduler path: we only warm leagues someone has
    imported (not every file ever cached). ``refresh_all_known`` (glob) remains
    for tooling/tests."""
    ids = await _ids_provider()
    await _refresh_ids(ids, cache_dir, _refresh_league, _client_factory)


async def auto_refresh_loop(
    cache_dir: Path,
    interval_seconds: int,
    *,
    _initial_delay: float = 2.0,
) -> None:
    """Background loop: re-warm member leagues almost immediately on startup (so a
    deploy / schema bump rebuilds the cache before users arrive), then every
    interval. The short delay just lets the server finish booting."""
    try:
        await asyncio.sleep(_initial_delay)
        while True:
            try:
                from app.services.generation.scheduler import enqueue_members
                await enqueue_members()
            except Exception:
                log.exception("auto-refresh cycle failed")
            await asyncio.sleep(interval_seconds)
    except asyncio.CancelledError:
        log.info("auto-refresh loop cancelled")
        raise
