"""Free collection/admission/publication sentinels. No paid transport on holds."""
import copy
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.services.generation.models import GenerationOperation, LeagueSeason, ProviderAttempt
from app.services.generation.store import Held, dump
from tests.test_generation_gateway import FakeTransport, REQUEST, seed_job
from tests.test_recap_readiness import snapshot


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("TRADE_GRADER_ADMIN_EMAILS", "owner@test.local")
    from tests.recap_fixtures import install_recap_policy
    return install_recap_policy(monkeypatch)


class Sources:
    fail_bracket = False
    fail_matchups = False
    season = 2026
    week = 5

    async def get_players(self):
        return {'p1': {'full_name': 'Synthetic Quarterback', 'fantasy_positions': ['QB']},
                'p2': {'full_name': 'Synthetic Runner', 'fantasy_positions': ['RB']}}

    async def get_recap_source(self, path):
        if path.endswith("/state/nfl"):
            data = {"season": str(self.season), "week": self.week, "season_type": "regular"}
        elif path.endswith("/users"):
            data = [{"user_id": f"owner-{i}", "display_name": f"Owner {i}"} for i in (1, 2)]
        elif path.endswith("/rosters"):
            data = [{"roster_id": i, "owner_id": f"owner-{i}"} for i in (1, 2)]
        elif "bracket" in path:
            if self.fail_bracket:
                return {"ok": False, "error": "http_503", "source": path}
            data = []
        elif "matchups" in path:
            if self.fail_matchups:
                return {"ok": False, "error": "timeout", "source": path}
            data = copy.deepcopy(snapshot()["scores"]["4"])
        else:
            data = {"season": str(self.season), "name": "Synthetic League", "roster_positions": ["QB", "RB", "BN"], "settings": {
                "playoff_week_start": 15, "playoff_round_type": 0, "playoff_teams": 6}}
        return {"ok": True, "data": data, "raw": dump(data), "source": path, "provider_timestamp": "synthetic"}


@pytest.mark.asyncio
async def test_free_player_collection_refreshes_real_shared_cache_without_caching_failures(tmp_path):
    # Mutation: reuse stale metadata forever, ignore explicit refresh, or cache failed/invalid provider data.
    import os
    from app.services.recap_video.collector import refresh_player_metadata
    from app.services.recap_video.contracts import player_evidence
    class Client(Sources):
        calls = 0
        result = {'p1': {'full_name': 'Initial Name', 'fantasy_positions': ['QB']}}
        async def get_players(self):
            self.calls += 1
            if isinstance(self.result, Exception):
                raise self.result
            return self.result
    client = Client()
    await refresh_player_metadata(client, tmp_path)
    path = tmp_path / 'scoring' / 'players.json'
    await refresh_player_metadata(client, tmp_path)
    assert client.calls == 1
    os.utime(path, (0, 0))
    client.result = {'p1': {'full_name': 'Updated Name', 'fantasy_positions': ['QB']}}
    await refresh_player_metadata(client, tmp_path)
    assert client.calls == 2
    assert player_evidence(snapshot(), tmp_path)['players']['p1']['name'] == 'Updated Name'
    retained = path.read_bytes()
    for invalid in ({}, {'p1': None}, TimeoutError('synthetic timeout')):
        client.result = invalid
        with pytest.raises((ValueError, TimeoutError)):
            await refresh_player_metadata(client, tmp_path, force=True)
        assert path.read_bytes() == retained
    assert client.calls == 5


@pytest.fixture
def free_sources(monkeypatch):
    async def inventory(season):
        return {"season": season, "version": f"synthetic-v1-{season}", "revision": "qualified-v1", "games": [{
            "event_id": "synthetic-game", "source_id": "synthetic-source", "home": "BUF", "away": "NE",
            "week": 4, "gameday": "2026-10-11", "kickoff": "2026-10-11T17:00:00Z"}],
            "source_bytes": {}, "provenance": {"qualification": "synthetic-test"}}
    async def scoreboard(season, week):
        games = copy.deepcopy(snapshot()["observed_games"])
        games[0]["kickoff"] = "2026-10-11T17:00:00Z"
        return {"games": games, "raw": "synthetic-scoreboard",
                "source": "synthetic-source", "provider_timestamp": "synthetic"}
    monkeypatch.setattr("app.services.recap_video.collector.fetch_inventory", inventory)
    monkeypatch.setattr("app.services.recap_video.collector.fetch_week_evidence", scoreboard)
    return Sources()


@pytest.mark.asyncio
async def test_collection_persists_due_time_then_complete_private_packet(maker, tmp_path, enabled, free_sources):
    from app.services.recap_video.collector import collect_recap
    from app.services.analyst_store import AnalystStore
    from app.services.generation.recap_models import RecapEpisode, RecapObservation, RecapScheduleInventory
    from app.services.generation.planner import collect_analyst
    from app.services.generation.models import GenerationCandidate
    from app.services.generation.recap_budget import episode_identity
    await seed_job(maker)
    async with maker.begin() as db:
        (await db.get(LeagueSeason, "synthetic")).latest_week = 4
    @asynccontextmanager
    async def fence():
        async with maker.begin() as db:
            yield db
    start = int(datetime(2026, 10, 13, 14, tzinfo=timezone.utc).timestamp())
    assert await collect_recap(free_sources, "synthetic", tmp_path, fence, start)
    from app.services.recap_video.contracts import player_evidence
    metadata = player_evidence(snapshot(), tmp_path)
    assert metadata['available']
    assert metadata['players']['p1']['name'] == 'Synthetic Quarterback'
    assert (tmp_path / 'scoring' / 'players.json').exists()
    assert not (tmp_path / 'players.json').exists()
    assert not AnalystStore(tmp_path).editions("synthetic")
    assert await collect_recap(free_sources, "synthetic", tmp_path, fence, start + 30)
    async with maker() as db:
        assert len(list((await db.scalars(select(RecapObservation))).all())) == 1
        row = await db.get(RecapEpisode, episode_identity("series", 2026, "4"))
        assert row.next_observation_at == start + 900
        assert len(list((await db.scalars(select(RecapScheduleInventory))).all())) == 1
    await collect_recap(free_sources, "synthetic", tmp_path, fence, start + 3600)
    assert len(AnalystStore(tmp_path).editions("synthetic")) == 1
    assert AnalystStore(tmp_path).published_editions("synthetic") == []
    async with maker.begin() as db:
        await collect_analyst(db, "synthetic", "series", tmp_path)
        candidate = await db.scalar(select(GenerationCandidate).where(GenerationCandidate.feature == "analyst"))
        payload = json.loads(candidate.payload_json)
        assert payload["source_snapshot"]["scores"]["4"][0]["points"] == "100.0100"
        assert payload["source_snapshot"]["starters"]["4"]["1"] == ["p1", "p2"]
        assert payload["source_snapshot"]["roster_positions"] == ["QB", "RB", "BN"]
        assert payload["source_snapshot"]["player_metadata"]["available"] is False
        assert payload["recap_facts_digest"]
    free_sources.fail_matchups = True
    with pytest.raises(RuntimeError, match="recap_collection_failed"):
        await collect_recap(free_sources, "synthetic", tmp_path, fence, start + 4500)
    async with maker() as db:
        row = await db.get(RecapEpisode, episode_identity("series", 2026, "4"))
        assert row.lifecycle == "held"
        assert len(list((await db.scalars(select(RecapObservation))).all())) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy', [False, True])
async def test_yahoo_enters_shared_correction_workflow(maker, tmp_path, enabled, free_sources, legacy):
    from tests.test_generation_yahoo_authorization import seed_yahoo, LEAGUE
    from app.services.recap_video.collector import collect_recap
    from app.services.generation.recap_models import RecapEpisode
    from app.services.analyst_store import AnalystStore
    await seed_yahoo(maker)
    async with maker.begin() as db:
        (await db.get(LeagueSeason, LEAGUE)).latest_week = 4
    @asynccontextmanager
    async def fence():
        async with maker.begin() as db:
            yield db
    start = int(datetime(2026, 10, 13, 14, tzinfo=timezone.utc).timestamp())
    store = AnalystStore(tmp_path)
    if legacy:
        store.save(LEAGUE, {'season': 2026, 'week': 4, 'league_name': 'Saved league',
            'generated_at': '2026-10-13T14:00:00Z', 'model': 'saved', 'edition_type': 'roast',
            'markdown': 'Existing reviewed recap.', 'facts': {}})
        original = store.edition_path(LEAGUE, 2026, 4).read_bytes()
    assert await collect_recap(free_sources, LEAGUE, tmp_path, fence, start)
    assert await collect_recap(free_sources, LEAGUE, tmp_path, fence, start + 3600)
    async with maker() as db:
        episode = await db.scalar(select(RecapEpisode))
        assert episode.league_id == LEAGUE and episode.admitted_at
    if legacy:
        assert store.edition_path(LEAGUE, 2026, 4).read_bytes() == original
        assert len(store.published_editions(LEAGUE)) == 1
        async with maker() as db:
            assert not list((await db.scalars(select(ProviderAttempt))).all())
        return
    edition = store.editions(LEAGUE)[0]
    assert edition['facts']['text_contract'] == 'period-text-v1'
    assert edition['facts']['source_snapshot']['scores']['4'][0]['points'] == '100.0100'


@pytest.mark.asyncio
async def test_yahoo_recap_throttle_preserves_free_worker_backoff(maker, tmp_path, enabled, free_sources):
    from tests.test_generation_yahoo_authorization import seed_yahoo, LEAGUE
    from app.services.recap_video.collector import collect_recap
    from app.services.generation.yahoo_backoff import throttle_error
    from sleeper_dynasty.api.yahoo import YahooRateLimitError
    await seed_yahoo(maker)
    class Throttled(Sources):
        calls = 0
        async def get_recap_source(self, path):
            self.calls += 1
            raise YahooRateLimitError('Synthetic provider throttle', retry_after=1800)
    @asynccontextmanager
    async def fence():
        async with maker.begin() as db:
            yield db
    client = Throttled()
    with pytest.raises(RuntimeError) as exc:
        await collect_recap(client, LEAGUE, tmp_path, fence, 5000)
    assert throttle_error(exc.value) is not None
    assert throttle_error(exc.value).retry_after == 1800
    assert client.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change,code", [({"observed_games": []}, "schedule_incomplete"),
    ({"inventory_verified": False}, "schedule_inventory_unqualified"),
    ({"pairings": []}, "participant_incomplete"), ({"bracket": {"ok": False}}, "bracket_unavailable"),
    ({"source_errors": ["timeout"]}, "source_error")])
async def test_incomplete_snapshot_cannot_reach_paid_gateway(maker, enabled, change, code):
    from app.services.recap_video.readiness import observe_period
    from app.services.recap_video.contracts import EpisodeKey
    from app.services.generation.gateway import Gateway
    await seed_job(maker)
    async with maker.begin() as db:
        (await db.get(LeagueSeason, "synthetic")).latest_week = 4
        s = snapshot()
        s.update(change)
        await observe_period(db, EpisodeKey("series", 2026, "4"), s, 1000)
        job = await db.get(GenerationOperation, "job")
        job.feature = "analyst"
        job.payload_json = dump({"season": 2026, "week": 4, "recap_facts_digest": "stale"})
    transport = FakeTransport()
    with pytest.raises(Held, match=code):
        from app.services.generation.policy import Policy
        request = {**REQUEST, "model": Policy().features["analyst"].model}
        await Gateway(maker, transport, epoch="test-epoch").invoke("job", 1, 1, request)
    assert transport.sends == 0
    async with maker() as db:
        assert not list((await db.scalars(select(ProviderAttempt))).all())


def test_playoff_budget_identity_uses_round_not_archive_week():
    from app.services.generation.recap_budget import operation_episode, episode_identity
    payload = {"season": 2026, "week": 17, "period_id": "playoff:3", "edition": {
        "season": 2026, "week": 17, "facts": {"period_id": "playoff:3"}}}
    job = SimpleNamespace(series_id="series", payload_json=dump(payload))
    assert operation_episode(job) == episode_identity("series", 2026, "playoff:3")
    payload["edition"]["facts"]["period_id"] = "playoff:2"
    job.payload_json = dump(payload)
    with pytest.raises(Held, match="identity_conflict"):
        operation_episode(job)


@pytest.mark.asyncio
async def test_new_publication_rechecks_current_evidence_and_retains_old_editions(maker, tmp_path, enabled):
    from app.services.analyst_store import AnalystEdition, AnalystStore
    from app.services.recap_video.readiness import observe_period, competitive_digest
    from app.services.recap_video.contracts import EpisodeKey
    from app.services.generation.models import ContentArtifact, GenerationOutbox
    from app.services.generation.publication import drain
    from app.services.generation.recap_models import RecapEpisode
    from app.services.generation.store import digest
    await seed_job(maker)
    key, s = EpisodeKey("series", 2026, "4"), snapshot()
    async with maker.begin() as db:
        (await db.get(LeagueSeason, "synthetic")).latest_week = 4
        ident = await observe_period(db, key, s, 1000)
    content = AnalystEdition.model_validate({"season": 2026, "week": 4, "league_name": "Synthetic",
        "generated_at": "2026-10-13T14:00:00Z", "model": "synthetic", "markdown": "Reviewed roast.", "facts": {}}).model_dump()
    store = AnalystStore(tmp_path)
    store.save("synthetic", {**content, "week": 1})
    original = store.edition_path("synthetic", 2026, 1).read_bytes()
    async with maker.begin() as db:
        await observe_period(db, key, s, 4600)
        db.add(ContentArtifact(id="new", series_id="series", league_id="synthetic", feature="analyst",
            subject="synthetic-edition", revision=1, payload_json=dump(content), digest=digest(content),
            facts_json=dump({"season": 2026, "week": 4, "recap_facts_digest": competitive_digest(s)}), provenance="managed"))
        db.add(GenerationOutbox(key="new", kind="artifact", payload_json=dump({"artifact_id": "new"})))
        await observe_period(db, key, {**s, "observed_games": []}, 5500)
    await drain(maker, tmp_path)
    assert not store.edition_path("synthetic", 2026, 4).exists()
    assert store.edition_path("synthetic", 2026, 1).read_bytes() == original
    async with maker.begin() as db:
        await observe_period(db, key, s, 6400)
    async with maker.begin() as db:
        await observe_period(db, key, s, 10000)
    await drain(maker, tmp_path)
    assert store.edition_path("synthetic", 2026, 4).exists()
    async with maker() as db:
        assert (await db.get(RecapEpisode, ident)).article_digest == digest(content)


@pytest.mark.asyncio
async def test_authorization_requires_ready_episode_and_bound_digest(maker, enabled):
    from app.services.generation.commands import authorize_candidate
    from app.services.generation.models import GenerationCandidate
    from app.services.recap_video.readiness import observe_period, competitive_digest
    from app.services.recap_video.contracts import EpisodeKey
    await seed_job(maker)
    s, key = snapshot(), EpisodeKey("series", 2026, "4")
    async with maker.begin() as db:
        (await db.get(LeagueSeason, "synthetic")).latest_week = 4
        await observe_period(db, key, s, 1000)
        db.add(GenerationCandidate(key="recap", series_id="series", league_id="synthetic", feature="analyst",
            subject="recap", event="2026:week:04", digest="request", payload_json=dump({
                "season": 2026, "week": 4, "recap_facts_digest": competitive_digest(s)})))
    async with maker.begin() as db:
        with pytest.raises(Held, match="facts_unstable"):
            await authorize_candidate(db, "recap", actor_id="owner", actor_kind="admin", reason="Test", authorization_key="first")
        await observe_period(db, key, s, 4600)
        row = await authorize_candidate(db, "recap", actor_id="owner", actor_kind="admin", reason="Test", authorization_key="first")
        assert row.feature == "analyst"
        from app.services.generation.models import stamp
        row.state, row.generation, row.lease_until = "running", 1, stamp() + 600
    async with maker.begin() as db:
        await observe_period(db, key, {**s, "observed_games": [
            {**s["observed_games"][0], "home": "NYJ"}]}, 5500)
    transport = FakeTransport()
    from app.services.generation.gateway import Gateway
    with pytest.raises(Held, match="facts_unstable"):
        await Gateway(maker, transport, epoch="test-epoch").invoke(row.id, 1, 1, REQUEST)
    assert transport.sends == 0


@pytest.mark.asyncio
async def test_enabled_collector_failure_surfaces_to_free_job(tmp_path, monkeypatch):
    from app.services.analyst import generate_analyst
    async def failed(*args):
        raise RuntimeError("recap_collection_failed: source unavailable; retry")
    monkeypatch.setattr("app.services.recap_video.collector.collect_recap", failed)
    with pytest.raises(RuntimeError, match="recap_collection_failed"):
        await generate_analyst(None, SimpleNamespace(league_id="synthetic"), tmp_path)


@pytest.mark.asyncio
async def test_unexpected_source_failure_invalidates_previously_ready_period(maker, tmp_path, enabled, free_sources, monkeypatch):
    from app.services.recap_video.collector import collect_recap
    from app.services.generation.recap_models import RecapEpisode
    await seed_job(maker)
    @asynccontextmanager
    async def fence():
        async with maker.begin() as db:
            yield db
    start = int(datetime(2026, 10, 13, 14, tzinfo=timezone.utc).timestamp())
    async with maker.begin() as db:
        (await db.get(LeagueSeason, "synthetic")).latest_week = 4
    await collect_recap(free_sources, "synthetic", tmp_path, fence, start)
    await collect_recap(free_sources, "synthetic", tmp_path, fence, start + 3600)
    async def malformed(*args):
        return {"ok": True, "data": {"week": "not-a-week", "season": "2026", "settings": {}}, "raw": "bad"}
    monkeypatch.setattr(free_sources, "get_recap_source", malformed)
    with pytest.raises(RuntimeError, match="recap_collection_failed"):
        await collect_recap(free_sources, "synthetic", tmp_path, fence, start + 4500)
    async with maker() as db:
        row = await db.scalar(select(RecapEpisode))
        assert row.lifecycle == "held" and row.hold == "source_error"


@pytest.mark.asyncio
@pytest.mark.parametrize("manual_feature", ["analyst", "recap_video"])
async def test_manual_collection_needs_explicit_current_campaign_approval(maker, tmp_path, enabled, free_sources, manual_feature):
    from app.services.recap_video.collector import collect_recap
    from app.services.generation.recap_models import RecapEpisode
    from app.services.generation.planner import collect_analyst, automatic_eligibility
    from app.services.generation.models import GenerationCandidate
    from app.services.generation.administration import preview, apply_campaign
    from app.services.generation.commands import authorize_candidate
    from app.services.analyst_store import AnalystStore
    await seed_job(maker)
    enabled[manual_feature]["mode"] = "manual"
    @asynccontextmanager
    async def fence():
        async with maker.begin() as db:
            yield db
    async with maker.begin() as db:
        (await db.get(LeagueSeason, "synthetic")).latest_week = 4
    start = int(datetime(2026, 10, 13, 14, tzinfo=timezone.utc).timestamp())
    await collect_recap(free_sources, "synthetic", tmp_path, fence, start)
    await collect_recap(free_sources, "synthetic", tmp_path, fence, start + 3600)
    assert AnalystStore(tmp_path).published_editions("synthetic") == []

    async with maker.begin() as db:
        episode = await db.scalar(select(RecapEpisode))
        assert episode.admitted_at == 0 and episode.hold == "manual_approval_required"
        await collect_analyst(db, "synthetic", "series", tmp_path)
        candidate = await db.scalar(select(GenerationCandidate).where(GenerationCandidate.feature == "analyst"))
        assert candidate and json.loads(candidate.payload_json)["recap_facts_digest"] == episode.facts_digest
        assert await automatic_eligibility(db, await db.get(LeagueSeason, "synthetic"), "analyst",
            json.loads(candidate.payload_json), start + 3600) == "manual_approval_required"
        with pytest.raises(Held, match="manual_only|manual_approval_required"):
            await authorize_candidate(db, candidate.key, actor_id="owner", actor_kind="scheduler",
                reason="Automatic cannot approve manual work", authorization_key="automatic")
        assert episode.admitted_at == 0
        manifest = await preview(db, [candidate.key], "owner", "Approve synthetic current recap")
        assert episode.admitted_at == 0
        response = await apply_campaign(db, manifest["id"], manifest["digest"], "owner", "Explicit approval")
        assert len(response["jobs"]) == 1 and episode.admitted_at > 0 and episode.lifecycle == "ready"
        approved = await db.get(GenerationOperation, response["jobs"][0])
        assert approved.actor_kind == "admin" and approved.actor_id == "owner"
        assert not list((await db.scalars(select(ProviderAttempt))).all())
    assert AnalystStore(tmp_path).published_editions("synthetic") == []
    # Existing approved manual work remains usable through later stages and
    # rollover, with real gateway accounting against an in-memory transport.
    from tests.test_generation_gateway import BODY
    from app.services.generation.gateway import Gateway
    from app.services.generation.models import stamp
    from app.services.generation.artifacts import save_artifact
    from app.services.generation.features import ValidatedOutput
    from app.services.generation.publication import drain
    from app.services.generation.store import digest
    model = json.loads(approved.policy_json)["policy"]["features"]["analyst"]["model"]
    transport = FakeTransport(body=dump({**BODY, "model": model}))
    async with maker.begin() as db:
        job = await db.get(GenerationOperation, approved.id)
        job.state, job.generation, job.lease_until = "running", 1, stamp() + 600
        (await db.get(LeagueSeason, "synthetic")).latest_week = 5
    gateway = Gateway(maker, transport, epoch="test-epoch")
    enabled["recap_video"]["paused"] = True
    with pytest.raises(Held, match="recap_feature_paused"):
        await gateway.invoke(approved.id, 1, 1, {**REQUEST, "model": model})
    assert transport.sends == 0
    enabled["recap_video"]["paused"] = False
    for stage in (1, 2):
        assert (await gateway.invoke(approved.id, 1, stage, {**REQUEST, "model": model}))["id"] == BODY["id"]
    assert transport.sends == 2
    async with maker.begin() as db:
        edition = {**json.loads(approved.payload_json)["edition"], "edition_type": "roast", "markdown": "Synthetic reviewed recap."}
        artifact = await save_artifact(db, approved.id, 1, ValidatedOutput(
            payload=edition, digest=digest(edition), snapshot_digest=approved.request_digest, stages=2))
    await drain(maker, tmp_path)
    assert AnalystStore(tmp_path).published_editions("synthetic")[0]["markdown"] == "Synthetic reviewed recap."
    async with maker() as db:
        assert (await db.get(RecapEpisode, episode.episode_id)).article_digest == artifact.digest


@pytest.mark.asyncio
@pytest.mark.parametrize("block,code", [("actor", "admin_permission_removed"),
    ("rollover", "historical_approval_required"), ("recap_pause", "recap_feature_paused"),
    ("global_pause", "owner_paused"), ("membership", "recap_authority_missing"),
    ("incomplete", "schedule_incomplete"), ("changed", "recap_facts_changed"),
    ("reason", "An audit reason is required")])
async def test_failed_manual_authorization_never_admits(maker, enabled, block, code):
    from app.db.models import User, LeagueMembership
    from app.services.generation.commands import authorize_candidate
    from app.services.generation.models import GenerationCandidate, GenerationControl
    from app.services.generation.recap_models import RecapEpisode
    from app.services.recap_video.readiness import observe_period, competitive_digest
    from app.services.recap_video.contracts import EpisodeKey
    await seed_job(maker)
    enabled["recap_video"]["mode"] = "manual"
    s, key = snapshot(), EpisodeKey("series", 2026, "4")
    async with maker.begin() as db:
        season = await db.get(LeagueSeason, "synthetic")
        season.latest_week = 4
        ident = await observe_period(db, key, s, 1000)
        await observe_period(db, key, s, 4600)
        db.add(GenerationCandidate(key="manual", series_id="series", league_id="synthetic", feature="analyst",
            subject="recap", event="2026:week:04", digest="request", payload_json=dump({
                "season": 2026, "week": 4, "recap_facts_digest": competitive_digest(s)})))
        if block == "actor":
            (await db.get(User, "owner")).is_admin = False
        elif block == "rollover":
            season.latest_week = 5
        elif block == "recap_pause":
            enabled["recap_video"]["paused"] = True
        elif block == "global_pause":
            (await db.get(GenerationControl, "global")).hold = "owner_paused"
        elif block == "membership":
            await db.delete(await db.scalar(select(LeagueMembership)))
        elif block == "incomplete":
            await observe_period(db, key, {**s, "observed_games": []}, 5500)
        elif block == "changed":
            revised = {**s, "observed_games": [
                {**s["observed_games"][0], "home": "NYJ"}]}
            await observe_period(db, key, revised, 5500)
            await observe_period(db, key, revised, 9100)
        with pytest.raises((Held, ValueError), match=code):
            await authorize_candidate(db, "manual", actor_id="owner", actor_kind="admin",
                reason="" if block == "reason" else "Attempt synthetic approval", authorization_key="manual")
        assert (await db.get(RecapEpisode, ident)).admitted_at == 0
        assert not await db.scalar(select(GenerationOperation).where(GenerationOperation.authorization_key == "manual"))
        assert not list((await db.scalars(select(ProviderAttempt))).all())


@pytest.mark.asyncio
@pytest.mark.parametrize('transition', ['next_tuesday', 'new_season', 'explicit_refresh'])
async def test_reconciliation_cadence_never_suppresses_period_discovery(maker, tmp_path, enabled, free_sources, transition):
    # Removing current-period discovery while a prior episode is not due hides a new Tuesday.
    from app.services.recap_video.collector import collect_recap
    from app.services.generation.recap_models import RecapEpisode, RecapObservation
    await seed_job(maker)
    @asynccontextmanager
    async def fence():
        async with maker.begin() as db:
            yield db
    # Friday reconciliation moves to daily cadence. Monday's 15:00 check must
    # not suppress a newly discovered period at Tuesday's 14:00 release.
    start = int(datetime(2026, 10, 16, 14, tzinfo=timezone.utc).timestamp())
    await collect_recap(free_sources, 'synthetic', tmp_path, fence, start)
    check = start + 30
    if transition == 'next_tuesday':
        monday = int(datetime(2026, 10, 19, 15, tzinfo=timezone.utc).timestamp())
        await collect_recap(free_sources, 'synthetic', tmp_path, fence, monday)
        check = int(datetime(2026, 10, 20, 14, tzinfo=timezone.utc).timestamp())
    async with maker.begin() as db:
        old = await db.scalar(select(RecapEpisode))
        if transition != 'next_tuesday':
            old.next_observation_at = start + 86400
        assert old.next_observation_at > check
        before = old.latest_observation_id
        if transition == 'new_season':
            (await db.get(LeagueSeason, 'synthetic')).season = 2027
            free_sources.season = 2027
        elif transition == 'next_tuesday':
            free_sources.week = 6
    await collect_recap(free_sources, 'synthetic', tmp_path, fence, check,
        force=transition == 'explicit_refresh')
    async with maker() as db:
        rows = list((await db.scalars(select(RecapEpisode))).all())
        if transition == 'explicit_refresh':
            # The refresh ran now. It found the same week, so it stored nothing new.
            assert (rows[0].observed_at, rows[0].latest_observation_id) == (check, before)
        else:
            expected = (2027, '4') if transition == 'new_season' else (2026, '5')
            assert expected in {(r.season, r.period_id) for r in rows}


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_kickoff", [False, True])
async def test_unreachable_scoreboard_keeps_a_ready_recap_ready_with_the_same_facts(
        maker, tmp_path, enabled, free_sources, monkeypatch, stale_kickoff):
    """ESPN refused this server for two days in December 2026. League facts had
    not changed, so neither may the episode: stored inventory plus nflverse
    results carry it, and a final keeps the label it was first recorded with."""
    import httpx
    from app.services.recap_video import collector
    from app.services.recap_video.collector import collect_recap
    from app.services.generation.recap_models import RecapEpisode, RecapObservation
    from app.services.generation.recap_budget import episode_identity
    from sleeper_dynasty.api import nfl_inventory
    answering = collector.fetch_week_evidence
    async def overtime(season, week):
        evidence = await answering(season, week)
        evidence["games"][0]["status"] = "STATUS_FINAL_OVERTIME"
        return evidence
    monkeypatch.setattr(collector, "fetch_week_evidence", overtime)
    await seed_job(maker)
    async with maker.begin() as db:
        (await db.get(LeagueSeason, "synthetic")).latest_week = 4
    @asynccontextmanager
    async def fence():
        async with maker.begin() as db:
            yield db
    start = int(datetime(2026, 10, 13, 14, tzinfo=timezone.utc).timestamp())
    await collect_recap(free_sources, "synthetic", tmp_path, fence, start)
    await collect_recap(free_sources, "synthetic", tmp_path, fence, start + 3600)
    ident = episode_identity("series", 2026, "4")
    async with maker() as db:
        before = await db.get(RecapEpisode, ident)
        assert before.lifecycle == "ready"
        facts, count = before.facts_digest, len(list((await db.scalars(select(RecapObservation))).all()))

    def refuse(*args, **kwargs):
        request = httpx.Request("GET", "https://example.invalid")
        raise httpx.HTTPStatusError("403", request=request, response=httpx.Response(403, request=request))
    async def refused_inventory(season):
        refuse()
    async def refused_scoreboard(season, week):
        refuse()
    async def results():
        return (b"season,game_type,week,espn,home_team,away_team,home_score,away_score\n"
                b"2026,REG,4,synthetic-game,BUF,NE,27,24\n"), "synthetic"
    monkeypatch.setattr(collector, "fetch_inventory", refused_inventory)
    monkeypatch.setattr(collector, "fetch_week_evidence", refused_scoreboard)
    monkeypatch.setattr(nfl_inventory, "_schedule_csv", results)
    # One league's last final was recorded under an older schedule revision
    # (2026-12-04): its stale kickoff must not read as a schedule conflict.
    async with maker.begin() as db:
        for old in (await db.scalars(select(RecapObservation))).all() if stale_kickoff else []:
            snap = json.loads(old.snapshot_json)
            for game in snap["observed_games"]:
                game["kickoff"] = "1999-01-01T00:00Z"
            old.snapshot_json = json.dumps(snap)
    assert await collect_recap(free_sources, "synthetic", tmp_path, fence, start + 4500, force=True)
    async with maker() as db:
        after = await db.get(RecapEpisode, ident)
        rows = list((await db.scalars(select(RecapObservation).order_by(RecapObservation.observed_at))).all())
        latest = json.loads(rows[-1].snapshot_json)
        assert len(rows) == count + 1
        # A finished game's kickoff is not a fact about the recap either way.
        assert (after.lifecycle, after.hold, after.facts_digest) == ("ready", "", facts)
        assert latest["source_errors"] == [] and latest["inventory_verified"] is True
        assert latest["sources"]["scoreboard:4"]["fallback"] == "nflverse_results"
        assert latest["observed_games"][0]["status"] == "STATUS_FINAL_OVERTIME"


@pytest.mark.asyncio
async def test_unreachable_scoreboard_with_no_stored_inventory_still_stops(maker, tmp_path, enabled, free_sources, monkeypatch):
    import httpx
    from app.services.recap_video import collector
    from app.services.recap_video.collector import collect_recap
    async def refused(season):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(collector, "fetch_inventory", refused)
    await seed_job(maker)
    async with maker.begin() as db:
        (await db.get(LeagueSeason, "synthetic")).latest_week = 4
    @asynccontextmanager
    async def fence():
        async with maker.begin() as db:
            yield db
    start = int(datetime(2026, 10, 13, 14, tzinfo=timezone.utc).timestamp())
    with pytest.raises(RuntimeError, match="schedule_inventory_unqualified"):
        await collect_recap(free_sources, "synthetic", tmp_path, fence, start)


@pytest.mark.asyncio
async def test_earlier_weeks_nobody_collected_are_picked_up_a_few_at_a_time(maker, tmp_path, enabled, free_sources):
    # Mutation: collect only the current week, so a season joined late never fills in.
    from app.repositories.app_settings import set_monthly_budget
    from app.services.generation import planner
    from app.services.generation.recap_models import RecapEpisode
    from app.services.recap_video import collector
    await seed_job(maker)
    async with maker.begin() as db:
        (await db.get(LeagueSeason, "synthetic")).latest_week = 4
    @asynccontextmanager
    async def fence():
        async with maker.begin() as db:
            yield db
    async def weeks():
        async with maker() as db:
            return sorted((await db.scalars(select(RecapEpisode.period_id))).all())
    start = int(datetime(2026, 10, 13, 14, tzinfo=timezone.utc).timestamp())
    planner._history_memo.clear()
    assert await collector.collect_recap(free_sources, "synthetic", tmp_path, fence, start)
    assert await weeks() == ["4"]  # no monthly limit: nothing older is touched
    async with maker.begin() as db:
        await set_monthly_budget(db, 50.0)
    planner._history_memo.clear()
    collector.BACKFILL_PER_PASS = 2
    try:
        for step in (1, 2):
            # An earlier week with no schedule on file is held by itself and
            # never fails the collection the current week depends on.
            assert await collector.collect_recap(free_sources, "synthetic", tmp_path, fence, start + step * 40)
            assert await weeks() == (["2", "3", "4"] if step == 1 else ["1", "2", "3", "4"])
    finally:
        collector.BACKFILL_PER_PASS = 3
        planner._history_memo.clear()


@pytest.mark.asyncio
async def test_a_video_for_an_earlier_week_still_waits_when_its_written_recap_does_not(maker):
    # Mutation: let the catch-up of written recaps start paid video work for every old week.
    from app.repositories.app_settings import set_monthly_budget
    from app.services.generation import planner
    await seed_job(maker)
    planner._history_memo.clear()
    async with maker.begin() as db:
        (await db.get(LeagueSeason, "synthetic")).latest_week = 4
        await set_monthly_budget(db, 50.0)
    planner._history_memo.clear()
    async with maker.begin() as db:
        holds = {}
        for week in (3, 4):
            row = await planner.observe(db, series_id="series", league_id="synthetic", feature="recap_video",
                subject=f"recap_video:e{week}", event=str(week),
                payload={"season": 2026, "week": week, "event_at": planner.stamp() + 10})
            holds[week] = row.hold
        assert holds[3] == "historical_approval_required" and holds[4] != "historical_approval_required"
    planner._history_memo.clear()


@pytest.mark.asyncio
async def test_one_weeks_failed_read_holds_that_week_only(maker, tmp_path, enabled, free_sources):
    # Mutation: mark every week of the league as failed, so each waits a day more.
    from app.services.generation.recap_models import RecapEpisode
    from app.services.recap_video.collector import collect_recap
    from app.services.recap_video.contracts import EpisodeKey
    from app.services.recap_video.readiness import observe_period
    await seed_job(maker)
    @asynccontextmanager
    async def fence():
        async with maker.begin() as db:
            yield db
    start = int(datetime(2026, 10, 13, 14, tzinfo=timezone.utc).timestamp())
    async with maker.begin() as db:
        (await db.get(LeagueSeason, "synthetic")).latest_week = 4
        earlier = {**snapshot(), "week": 3, "period_id": "3", "nfl_weeks": [3]}
        ident = await observe_period(db, EpisodeKey("series", 2026, "3"), earlier, start)
        row = await db.get(RecapEpisode, ident)
        row.next_observation_at = start + 86400
        before = (row.lifecycle, row.hold, row.observed_at, row.stable_since)
    assert before[1] != "source_error"
    free_sources.fail_matchups = True
    with pytest.raises(RuntimeError, match="recap_collection_failed: matchups:4:unavailable"):
        await collect_recap(free_sources, "synthetic", tmp_path, fence, start + 60)
    async with maker() as db:
        row = await db.get(RecapEpisode, ident)
        assert (row.lifecycle, row.hold, row.observed_at, row.stable_since) == before
        failed = await db.scalar(select(RecapEpisode).where(RecapEpisode.period_id == "4"))
        assert failed.hold == "source_error"
