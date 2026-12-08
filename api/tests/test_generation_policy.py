"""Mutation targets: strict booleans, hard pause intersection, stale revision CAS."""
import pytest
from app.services.generation.policy import Policy, effective, paid_capabilities
from pydantic import ValidationError


def test_defaults_require_explicit_activation():
    assert Policy().paused is True
    assert Policy().max_concurrency == 1
    assert Policy().features["analyst"].max_calls == 6


def test_text_reconciliation_defaults_on_without_authorizing_generation_or_media():
    policy = Policy()
    assert policy.recap_text_reconciliation is True
    assert policy.paused is True
    assert policy.features["analyst"].mode == "manual"
    assert policy.features["recap_video"].mode == "disabled"
    assert effective([("app", {"recap_text_reconciliation": False})])["policy"]["recap_text_reconciliation"] is False


@pytest.mark.asyncio
async def test_enabling_text_reconciliation_holds_accumulated_candidates(maker):
    from app.services.generation.administration import update_policy
    from app.services.generation.models import GenerationCandidate, LeagueSeason, LeagueSeries
    from app.services.generation.store import save_policy
    async with maker.begin() as db:
        db.add(LeagueSeries(id="text-series", lifecycle="active", hold="", activated_at=100, activation_week=1))
        db.add(LeagueSeason(league_id="text-league", provider="sleeper", provider_key="text-league",
            series_id="text-series", season=2026, latest_week=8))
        db.add(GenerationCandidate(key="text-backlog", series_id="text-series", league_id="text-league",
            feature="analyst", subject="text-subject", event="week-7", payload_json="{}", digest="old", hold=""))
        await save_policy(db, "app", {"paused": False, "recap_text_reconciliation": False}, 0, "owner", "setup")
    async with maker.begin() as db:
        await update_policy(db, "app", {"paused": False, "recap_text_reconciliation": True}, 1, "owner", "enable")
    async with maker() as db:
        assert (await db.get(GenerationCandidate, "text-backlog")).hold == "historical_approval_required"
        assert (await db.get(LeagueSeries, "text-series")).activation_week == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("feature,paused,reason", [
    ({"mode": "automatic"}, False, ""),
    ({"mode": "manual"}, False, "manual_approval_required"),
    ({"mode": "disabled"}, False, "recap_feature_paused"),
    ({"mode": "automatic", "paused": True}, False, "recap_feature_paused"),
    ({"mode": "automatic"}, True, "app_paused"),
])
async def test_default_text_workflow_preserves_analyst_authority(maker, feature, paused, reason):
    from tests.test_generation_gateway import seed_job
    from app.services.generation.store import save_policy
    from app.services.recap_video.contracts import EpisodeKey
    from app.services.recap_video.readiness import _authority_reason
    await seed_job(maker)
    async with maker.begin() as db:
        await save_policy(db, "app", {"paused": paused, "features": {"analyst": feature}}, 1, "owner", "setup")
        key = EpisodeKey("series", 2026, "4")
        assert await _authority_reason(db, key, "synthetic", automatic=True) == reason
        if not reason:
            assert await _authority_reason(db, key, "synthetic", automatic=True,
                media_checkpoint=True) == "recap_workflow_disabled"


@pytest.mark.parametrize("value", ["false", "true", 0, 1])
def test_truthy_string_is_not_a_boolean(value):
    with pytest.raises(ValidationError):
        Policy.model_validate({"paused": value})


def test_series_cannot_override_app_pause():
    result = effective([("app", {"paused": True}), ("series", {"paused": False})])
    assert result["policy"]["paused"] is True
    assert "app_paused" in result["blocked_by"]


def test_series_can_override_ordinary_feature_setting():
    result = effective([
        ("app", {"paused": False}),
        ("profile:dynasty", {"features": {"trade_story": {"mode": "manual"}}}),
        ("series", {"features": {"trade_story": {"mode": "automatic"}}}),
    ])
    assert result["policy"]["features"]["trade_story"]["mode"] == "automatic"
    assert result["sources"]["features.trade_story.mode"] == "series"


@pytest.mark.parametrize("raw", [None, {}, {"format": "redraft"}, {
    "format": "dynasty", "future_picks": "false", "roster_continuity": True,
    "multiyear_history": True,
}])
def test_missing_or_malformed_capabilities_are_not_paid_permission(raw):
    assert paid_capabilities(raw) is None


def test_redraft_evidence_remains_redraft():
    caps = paid_capabilities({"format": "redraft", "future_picks": False,
                              "roster_continuity": False, "multiyear_history": True})
    assert caps["format"] == "redraft"
    assert caps["future_picks"] is False


def test_unknown_features_and_unbounded_limits_rejected():
    for raw in ({"features": {"invented": {}}}, {"max_concurrency": 0},
                {"features": {"analyst": {"max_calls": 400}}}):
        with pytest.raises(ValidationError):
            Policy.model_validate(raw)


@pytest.mark.asyncio
async def test_stale_settings_write_cannot_resume_app(maker):
    from app.services.generation.store import Conflict, resolve_policy, save_policy
    async with maker.begin() as db:
        await save_policy(db, "app", {"paused": True}, 0, "owner", "pause")
    async with maker.begin() as db:
        with pytest.raises(Conflict):
            await save_policy(db, "app", {"paused": False}, 0, "owner", "stale form")
    async with maker() as db:
        assert (await resolve_policy(db))["policy"]["paused"] is True


@pytest.mark.asyncio
async def test_verified_season_renewal_inherits_series_hold(maker):
    from types import SimpleNamespace

    from app.services.generation.models import LeagueSeries
    from app.services.generation.registry import register_entry
    caps = {"format": "dynasty", "future_picks": True,
            "roster_continuity": True, "multiyear_history": True}
    def entry(lid, chain):
        return SimpleNamespace(league_id=lid, chain=chain, capabilities=caps,
            league_name_by_id={lid: "Same name"}, league_season_by_id={}, week_recap={})
    async with maker.begin() as db:
        first = await register_entry(db, entry("old", [
            {"league_id": "old", "season": 2025, "format_verified": True}]), verified=True)
        series = await db.get(LeagueSeries, first.series_id)
        series.hold = "owner_paused"
    async with maker.begin() as db:
        new = await register_entry(db, entry("new", [
            {"league_id": "new", "season": 2026, "format_verified": True},
            {"league_id": "old", "season": 2025, "format_verified": True}]), verified=True)
        other = await register_entry(db, entry("unrelated", [
            {"league_id": "unrelated", "season": 2026, "format_verified": True}]), verified=True)
        assert new.series_id == first.series_id
        assert other.series_id != new.series_id
        assert (await db.get(LeagueSeries, new.series_id)).hold == "owner_paused"


@pytest.mark.asyncio
async def test_captured_missing_format_payload_cannot_activate(maker):
    import json
    from pathlib import Path
    from types import SimpleNamespace

    from app.services.generation.registry import register_entry, set_series
    raw = json.loads((Path(__file__).parents[2] / "tests/fixtures/league_meta.json").read_text())
    entry = SimpleNamespace(league_id=raw["league_id"], chain=[raw], capabilities={},
        league_name_by_id={raw["league_id"]: raw["name"]}, league_season_by_id={}, week_recap={})
    async with maker.begin() as db:
        season = await register_entry(db, entry, verified=True)
        with pytest.raises(ValueError, match="verify"):
            await set_series(db, season.series_id, expected_revision=1, lifecycle="active",
                profile="dynasty", actor="owner", reason="activate", activate=True)
def test_lower_scope_cannot_raise_app_concurrency_and_reports_true_pause_origin():
    from app.services.generation.policy import effective
    result = effective([("app", {"paused": True, "max_concurrency": 1}),
        ("profile:dynasty", {"paused": False, "max_concurrency": 4})])
    assert result["policy"]["max_concurrency"] == 1
    assert result["sources"]["paused"] == "app"
    assert result["sources"]["max_concurrency"] == "app"
def test_profile_cannot_raise_default_app_concurrency():
    from app.services.generation.policy import effective
    resolved = effective([("app", {"paused": False}), ("profile:dynasty", {"max_concurrency": 4})])
    assert resolved["policy"]["max_concurrency"] == 1
    assert effective([("app", {"paused": False, "max_concurrency": 4})])["policy"]["max_concurrency"] == 4
def test_six_call_recap_reserves_both_repairs_below_existing_episode_cap():
    # Mutation: reserve only the original four calls, or allow six video calls.
    import pytest
    from app.services.generation.accounting import bounded_plan
    from app.services.generation.policy import Policy
    policy = Policy.model_validate({"features": {"analyst": {
        "max_calls": 6, "model": "claude-sonnet-4-6", "max_tokens": 8192}}})
    feature = policy.features["analyst"].model_dump()
    plan = bounded_plan("synthetic", "analyst", feature, feature, 6)
    assert len(plan) == 6
    assert sum(row["max_microusd"] for row in plan) == 4_220_928
    assert sum(row["max_microusd"] for row in plan) < 5_000_000
    with pytest.raises(ValueError):
        Policy.model_validate({"features": {"recap_video": {"max_calls": 6}}})


@pytest.mark.asyncio
async def test_a_verified_league_with_a_member_switches_on_by_itself(maker):
    from types import SimpleNamespace

    from app.db.models import LeagueMembership, User
    from app.services.generation.models import LeagueSeries
    from app.services.generation.registry import activate_verified, register_entry
    caps = {"format": "redraft", "future_picks": False,
            "roster_continuity": False, "multiyear_history": False}
    def entry(lid, capabilities):
        return SimpleNamespace(league_id=lid, chain=[{"league_id": lid, "season": 2026,
            "format_verified": True}], capabilities=capabilities,
            league_name_by_id={lid: lid}, league_season_by_id={}, week_recap={})
    async with maker.begin() as db:
        ready = await register_entry(db, entry("ready", caps), verified=True)
        empty = await register_entry(db, entry("nobody", caps), verified=True)
        unproven = await register_entry(db, entry("unproven", {}), verified=True)
        paused = await register_entry(db, entry("paused", caps), verified=True)
        (await db.get(LeagueSeries, paused.series_id)).hold = "owner_paused"
        user = User(email="m@example.com", google_sub="g-member")
        db.add(user)
        await db.flush()
        for lid in ("ready", "unproven", "paused"):
            db.add(LeagueMembership(user_id=user.id, league_id=lid))
    async with maker.begin() as db:
        assert await activate_verified(db) == [ready.series_id]
        on = await db.get(LeagueSeries, ready.series_id)
        assert (on.lifecycle, on.hold, on.profile) == ("active", "", "redraft") and on.activated_at
        for other in (empty, unproven, paused):
            assert (await db.get(LeagueSeries, other.series_id)).lifecycle == "pending_verification"
        assert await activate_verified(db) == []
