"""The free narrator check runs only for work that can use it.

Production, 2026-12-09 to 12-24: 3234 checks prepared, 963 media worker leases
and not one narration, because every admitted episode got a new check hourly.
"""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.services.generation import planner
from app.services.generation.commands import REWRITE
from app.services.generation.models import (ContentArtifact, GenerationCandidate, GenerationOperation, GenerationPolicy,
    LeagueSeries)
from app.services.generation.recap_models import RecapAttention, RecapEpisode, RecapStage
from app.services.generation.store import digest, dump
from app.services.recap_video import qualification as q, workflow as w


async def ready_episode(maker, tmp_path, monkeypatch):
    """One calibrated automatic league, one admitted week, real preflight rows."""
    from tests.test_recap_video_script import seed
    real = w.require_media_preflight
    ident, _ = await seed(maker, tmp_path, monkeypatch)
    evidence = await w.require_media_preflight(None, ident)
    monkeypatch.setattr(w, "require_media_preflight", real)
    monkeypatch.setattr(w, "PREFLIGHT_CONFIG", lambda: {"voice": "synthetic"})
    monkeypatch.setenv("TRADE_GRADER_GENERATION_EXECUTION_EPOCH", "test-epoch")

    async def validate(db, stage, result):
        return evidence

    async def calibration(db, series_id, season):
        return SimpleNamespace(id="synthetic", actor_id="owner")

    monkeypatch.setitem(w.RESULT_VALIDATORS, "preflight", validate)
    monkeypatch.setattr(q, "calibration", calibration)
    clock = SimpleNamespace(now=w.stamp())
    monkeypatch.setattr(w, "stamp", lambda: clock.now)
    monkeypatch.setattr(planner, "stamp", lambda: clock.now)
    async with maker.begin() as db:
        policy = await db.get(GenerationPolicy, "app")
        value = json.loads(policy.value_json)
        value["features"]["recap_video"].update(mode="automatic", paused=False)
        value["features"]["analyst"].update(mode="automatic", paused=False)
        policy.value_json = json.dumps(value)
        # The seeded script job belongs to another subject; move it aside.
        (await db.get(GenerationOperation, "job")).state = "cancelled"
        (await db.get(ContentArtifact, "article")).created_at = clock.now
    return ident, clock


async def preflights(maker):
    async with maker() as db:
        return (await db.scalars(select(RecapStage).where(RecapStage.kind == "preflight")
            .order_by(RecapStage.revision))).all()


async def run_worker(maker, clock):
    """A media worker takes and completes one queued check, if there is one."""
    async with maker.begin() as db:
        lease = await w.claim_stage(db, "worker", {"preflight"}, clock.now)
        if not lease:
            return False
        await w.complete_stage(db, **{k: lease[k] for k in ("stage_id", "generation", "epoch", "input_digest")},
            result={"status": "ok", "asset_ids": [], "report": {}}, now=clock.now)
        return True


async def script_job(maker, ident, **fields):
    async with maker.begin() as db:
        db.add(GenerationOperation(**{**dict(id="script-job", kind="generation", feature="recap_video",
            league_id="synthetic", series_id="series", actor_id="owner", actor_kind="scheduler",
            subject="recap_video:" + ident, payload_json="{}", request_digest="x", authorization_key="first"), **fields}))
        (await db.get(RecapEpisode, ident)).lifecycle = "scripting"


@pytest.mark.asyncio
async def test_an_article_that_cannot_be_used_prepares_no_check(maker, tmp_path, monkeypatch):
    # Mutation: prepare the check before asking whether the article is usable.
    ident, clock = await ready_episode(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        (await db.get(RecapEpisode, ident)).article_digest = "no-such-article"
    for _ in range(3):
        await w.advance_media(maker)
        clock.now += w.PREFLIGHT_MAX_AGE
    assert await preflights(maker) == []
    async with maker() as db:
        # One steady reason, not a pair of reasons replacing each other hourly.
        row = await db.scalar(select(RecapAttention).where(RecapAttention.episode_id == ident))
        assert (row.state, row.reason) == ("needs_attention", "recap_article_unpublished")


@pytest.mark.asyncio
async def test_a_check_waiting_for_a_worker_is_not_replaced_and_its_hour_starts_when_done(
        maker, tmp_path, monkeypatch):
    # Mutation: age a queued check out while the controller waits for launch
    # capacity, or count its hour from the request.
    ident, clock = await ready_episode(maker, tmp_path, monkeypatch)
    for _ in range(4):
        await w.advance_media(maker)
        clock.now += w.PREFLIGHT_MAX_AGE
    rows = await preflights(maker)
    assert [r.state for r in rows] == ["queued"]
    assert await run_worker(maker, clock)
    async with maker.begin() as db:
        assert (await w.require_media_preflight(db, ident))["episode_id"] == ident
    clock.now += w.PREFLIGHT_MAX_AGE
    async with maker.begin() as db:
        with pytest.raises(w.Held, match="media_qualification_expired"):
            await w.require_media_preflight(db, ident)


@pytest.mark.asyncio
async def test_unused_checks_back_off_to_one_a_day(maker, tmp_path, monkeypatch):
    # Mutation: renew hourly for a script nothing admits.
    ident, clock = await ready_episode(maker, tmp_path, monkeypatch)
    done = 0
    for _ in range(7 * 24 * 2):
        await w.advance_media(maker)
        done += await run_worker(maker, clock)
        clock.now += 1800
    assert 7 <= done <= 12  # was 168
    async with maker.begin() as db:
        # New work starts the hourly pace again.
        (await db.get(ContentArtifact, "article")).created_at = clock.now
    clock.now += w.PREFLIGHT_MAX_AGE
    await w.advance_media(maker)
    assert await run_worker(maker, clock)


@pytest.mark.asyncio
@pytest.mark.parametrize("state,reason,expected", [
    ("needs_attention", "execution_failed", 0), ("cancelled", "owner_cancelled", 0),
    ("held", "recap_budget_combined_episode", 0), ("held", "media_qualification_expired", 1),
    ("queued", "", 1), ("running", "", 1)])
async def test_a_stopped_script_prepares_no_check(maker, tmp_path, monkeypatch, state, reason, expected):
    # Mutation: keep checking for an episode whose script is dead or blocked by money.
    ident, clock = await ready_episode(maker, tmp_path, monkeypatch)
    await script_job(maker, ident, state=state, reason=reason)
    await w.advance_media(maker)
    assert len(await preflights(maker)) == expected


@pytest.mark.asyncio
async def test_a_script_closed_for_rewriting_is_offered_again(maker, tmp_path, monkeypatch):
    # Mutation: leave the episode in "scripting", where nothing ever offers it
    # (weeks 9 to 12 and 14: five closures, no rewrite).
    from app.services.generation import worker
    from app.services.generation.models import LeagueSeries
    ident, clock = await ready_episode(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        series = await db.get(LeagueSeries, "series")
        series.name, series.activated_at = "Rico's Roughnecks", 1
    await w.advance_media(maker)
    assert await run_worker(maker, clock)
    await w.advance_media(maker)
    async with maker.begin() as db:
        candidate = await db.scalar(select(GenerationCandidate))
        assert candidate.eligible_at > 0
        candidate.eligible_at = 0  # admission took it
    await script_job(maker, ident, state="cancelled", reason=REWRITE, updated_at=clock.now)
    await w.advance_media(maker)
    async with maker() as db:
        assert (await db.get(RecapEpisode, ident)).lifecycle == "ready"
        candidate = await db.scalar(select(GenerationCandidate))
        assert candidate.eligible_at > 0 and candidate.hold == ""
        offered = await worker.automatic_candidates(db)
        assert [key.endswith(":rewrite1") for _, key in offered] == [True]


async def change_schedule_label(maker, ident, *, points=None):
    """The episode is observed again; the article is not rewritten."""
    from app.services.generation.recap_models import RecapObservation
    async with maker.begin() as db:
        episode = await db.get(RecapEpisode, ident)
        old = await db.get(RecapObservation, episode.latest_observation_id)
        source = json.loads(old.snapshot_json)
        article = await db.get(ContentArtifact, "article")
        payload = json.loads(article.payload_json)
        payload["facts"] = {**(payload.get("facts") or {}), "source_snapshot": json.loads(old.snapshot_json)}
        article.payload_json, article.digest = dump(payload), digest(payload)
        article.facts_json = dump({"recap_facts_digest": "the digest it was written under"})
        source["schedule_revision"] = "revised"
        if points:
            week = source["scores"]["4"]
            week[0]["points"] = points
            source["pairings"][0]["winner"] = 2
        episode.article_digest, episode.source_digest = article.digest, digest(source)
        old.snapshot_json, old.snapshot_digest = dump(source), digest(source)


@pytest.mark.asyncio
@pytest.mark.parametrize("points", [None, "1.01"])
async def test_only_a_changed_winner_blocks_the_video_of_an_article(maker, tmp_path, monkeypatch, points):
    # Mutation: compare only the two digests (week 13 blocked for two weeks), or
    # accept an article whose scores really changed.
    from app.services.recap_video.contracts import _published_article
    ident, clock = await ready_episode(maker, tmp_path, monkeypatch)
    await change_schedule_label(maker, ident, points=points)
    async with maker.begin() as db:
        episode = await db.get(RecapEpisode, ident)
        if points:
            with pytest.raises(w.Held, match="recap_article_facts_changed|recap_text_source"):
                await _published_article(db, episode)
        else:
            assert (await _published_article(db, episode))["artifact_id"] == "article"


@pytest.mark.asyncio
@pytest.mark.parametrize("reviewed", [True, False])
async def test_an_article_delivered_before_its_episode_is_attached_once_reviewed(
        maker, tmp_path, monkeypatch, reviewed):
    # Mutation: never look again, or attach an article with no review behind it.
    from app.services.recap_video import text_authority
    ident, clock = await ready_episode(maker, tmp_path, monkeypatch)

    async def review(db, episode):
        if not reviewed:
            raise w.Held("recap_text_original_review_required")
        return await db.get(ContentArtifact, "article"), {}, None

    monkeypatch.setattr(text_authority, "reviewed_article", review)
    async with maker.begin() as db:
        (await db.get(RecapEpisode, ident)).article_digest = ""
    await w.advance_media(maker)
    async with maker() as db:
        bound = (await db.get(RecapEpisode, ident)).article_digest
        assert bool(bound) is reviewed
        assert await db.scalar(select(func.count()).select_from(RecapStage)) == int(reviewed)


@pytest.mark.asyncio
async def test_an_article_from_other_facts_is_refused_without_writing_every_pass(maker, tmp_path, monkeypatch, caplog):
    # Mutation: attach first and check the facts second; the attachment is
    # rolled back and announced again on every pass, forever.
    from app.services.recap_video import text_authority
    ident, clock = await ready_episode(maker, tmp_path, monkeypatch)
    await change_schedule_label(maker, ident, points="1.01")

    async def review(db, episode):
        return await db.get(ContentArtifact, "article"), {}, None

    async def changed(db, episode, **kwargs):
        from app.services.generation.recap_models import RecapObservation
        return json.loads((await db.get(RecapObservation, episode.latest_observation_id)).snapshot_json)

    monkeypatch.setattr(text_authority, "reviewed_article", review)
    monkeypatch.setattr(text_authority, "current_source", changed)
    async with maker.begin() as db:
        (await db.get(RecapEpisode, ident)).article_digest = ""
    with caplog.at_level("INFO"):
        for _ in range(3):
            await w.advance_media(maker)
    assert "recap_article_bound" not in caplog.text
    assert caplog.text.count("state=needs_attention reason=recap_article_facts_changed") == 1
    async with maker() as db:
        assert (await db.get(RecapEpisode, ident)).article_digest == ""


@pytest.mark.asyncio
async def test_weeks_of_leagues_without_videos_do_not_crowd_out_the_video_league(maker, tmp_path, monkeypatch):
    # Mutation: take the 50 newest weeks of every league first; seen live 2026-12-29.
    ident, clock = await ready_episode(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        db.add(LeagueSeries(id="other", name="Other", profile="dynasty", lifecycle="active"))
        db.add(GenerationPolicy(scope="series:other", revision=1,
            value_json=json.dumps({"features": {"recap_video": {"mode": "disabled"}}})))
        for week in range(60):
            db.add(RecapEpisode(episode_id=f"other-{week}", series_id="other", season=2026, period_id=f"w{week}",
                league_id="elsewhere", week=week, nfl_weeks_json="[]", lifecycle="ready",
                admitted_at=1, observed_at=clock.now + 1000 + week))
        db.add(RecapAttention(key=digest(["other-1", "media_preparation"]), episode_id="other-1",
            state="needs_attention", reason="media_qualification_expired"))
    await w.advance_media(maker)
    assert [row.episode_id for row in await preflights(maker)] == [ident]
    async with maker() as db:
        assert (await db.get(RecapAttention, digest(["other-1", "media_preparation"]))).state == "resolved"


async def spent_unseen(maker, ident, clock, count=6):
    """Finished checks that ran out before the app reached this week."""
    for _ in range(count):
        await w.advance_media(maker)
        async with maker.begin() as db:
            for row in (await db.scalars(select(RecapStage).where(RecapStage.state == "queued"))).all():
                row.state, row.created_at = "succeeded", clock.now
                row.result_json = dump({"report": {"episode_id": ident}})
        clock.now += w.PREFLIGHT_MAX_WAIT + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [False, True])
async def test_checks_that_ran_out_unseen_do_not_cost_a_ready_week_a_day(maker, tmp_path, monkeypatch, caplog, blocked):
    # Mutation: count proofs the app never got to as unused work. Weeks 2 to 6
    # of the video league stood still that way on 2026-12-29.
    caplog.set_level("INFO")  # Another test may have left the loggers quieter.
    ident, clock = await ready_episode(maker, tmp_path, monkeypatch)
    await spent_unseen(maker, ident, clock)
    clock.now -= w.PREFLIGHT_MAX_WAIT + 1
    async with maker.begin() as db:
        for row in (await db.scalars(select(GenerationCandidate).where(GenerationCandidate.feature == "recap_video"))).all():
            await db.delete(row)
    count = len(await preflights(maker))
    if blocked:
        async def reserved(*args):
            return "monthly_limit_reserved"
        monkeypatch.setattr(planner, "waiting_reason", reserved)
    clock.now += w.PREFLIGHT_READY_WAIT - 60
    await w.advance_media(maker)
    assert len(await preflights(maker)) == count
    clock.now += 120
    await w.advance_media(maker)
    assert len(await preflights(maker)) == count + (0 if blocked else 1)
    assert ("reason=monthly_limit_reserved" in caplog.text) is blocked


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted,league,delivered,scores,reason", [
    (True, True, True, True, ""),
    (False, True, True, True, "recap_text_original_review_required"),
    (True, False, True, True, "recap_text_original_review_required"),
    (True, True, False, True, "recap_text_article_changed"),
    (True, True, True, False, "recap_article_facts_changed")])
async def test_only_the_week_the_owner_accepted_needs_no_review_record(
        maker, tmp_path, monkeypatch, accepted, league, delivered, scores, reason):
    # Mutation: let any unreviewed recap through, or drop the other checks with it.
    from app.services.generation.models import GenerationOutbox
    from app.services.recap_video import text_authority, video_scope
    from app.services.recap_video.contracts import bind_delivered_article
    ident, _ = await ready_episode(maker, tmp_path, monkeypatch)
    monkeypatch.setattr(text_authority, "OWNER_ACCEPTED_WEEKS", {(2026, 4 if accepted else 2)})

    async def named(db, series_id):
        return league

    monkeypatch.setattr(video_scope, "is_video_series", named)
    if not scores:
        await change_schedule_label(maker, ident, points="1.01")
    async with maker.begin() as db:
        episode, article = await db.get(RecapEpisode, ident), await db.get(ContentArtifact, "article")
        episode.article_digest, article.provenance = "", "legacy_unreviewed"
        (await db.scalar(select(GenerationOutbox).where(GenerationOutbox.key == "artifact:article"))).delivered = delivered
        if reason:
            with pytest.raises(w.Held, match=reason):
                await bind_delivered_article(db, episode)
            assert episode.article_digest == ""
        else:
            assert await bind_delivered_article(db, episode)
            assert episode.article_digest == article.digest


def test_the_owner_accepted_one_week():
    # Mutation: widen the exception without the owner.
    from app.services.recap_video.text_authority import OWNER_ACCEPTED_WEEKS
    assert OWNER_ACCEPTED_WEEKS == {(2026, 2)}


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,expected", [("input_revision_required", 0), ("", 1)])
async def test_a_video_waiting_for_narration_credits_renews_no_check(maker, tmp_path, monkeypatch, reason, expected):
    # Mutation: renew hourly for queued steps behind a refused one (2026-12-31:
    # three such weeks used every worker launch of the day).
    ident, clock = await ready_episode(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        (await db.get(RecapEpisode, ident)).lifecycle = "narration"
        for chunk, kind in enumerate(("narrate", "speech_check")):
            db.add(RecapStage(id=kind, episode_id=ident, revision=1, kind=kind, chunk=chunk, script_id="script",
                operation_id="job", predecessor_id="narrate" if chunk else "", input_json="{}", input_digest="x",
                policy_digest="x", epoch="test-epoch", state="held" if reason and not chunk else "queued",
                reason="" if chunk else reason))
    await w.advance_media(maker)
    assert len(await preflights(maker)) == expected
