import json

import pytest
from sqlalchemy import select

from app.services.generation.store import Held, dump


@pytest.mark.asyncio
async def test_the_named_league_gets_videos_and_every_other_league_gets_none(maker, tmp_path, monkeypatch):
    # Owner decision 2026-12-08: videos only for the league they named, with no
    # approvals. Mutations: leave the feature on elsewhere; leave "disabled" at
    # the app level (which also switches the named league off); skip the
    # calibration copy or the members grant; leave a stopped job elsewhere.
    from tests.test_recap_qualification import qualified_series
    from app.services.generation import recap_models as m
    from app.services.generation.models import (GenerationOperation, GenerationPolicy, LeagueSeason,
        LeagueSeries)
    from app.services.generation.store import resolve_policy
    from app.services.recap_video import video_scope
    await qualified_series(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        (await db.get(LeagueSeries, 'series')).name = 'Some Other League'
        db.add(LeagueSeries(id='rico', name='Rico’s Roughnecks', lifecycle='active', hold='', activated_at=1))
        db.add(LeagueSeason(league_id='470.l.1', provider='yahoo', provider_key='470.l.1', series_id='rico',
            season=2026, verified_at=1))
        db.add(GenerationOperation(id='stuck', kind='generation', feature='recap_video', league_id='synthetic',
            series_id='series', actor_id='owner', actor_kind='scheduler', state='needs_attention',
            reason='execution_failed', payload_json='{}', request_digest='x'))
    async with maker.begin() as db:
        first = await video_scope.apply(db)
    assert first['leagues'] == 1 and first['calibrated'] == 1 and first['authorized'] == 1
    assert first['cancelled'] == 1 and first['policies'] >= 2
    async with maker.begin() as db:
        on = (await resolve_policy(db, 'rico'))['policy']['features']['recap_video']
        off = (await resolve_policy(db, 'series'))['policy']['features']['recap_video']
        assert on['mode'] == 'automatic' and not on['paused']
        assert off['mode'] == 'disabled'
        assert (await db.get(GenerationOperation, 'stuck')).state == 'cancelled'
        copy = await db.scalar(select(m.RecapCalibration).where(m.RecapCalibration.series_id == 'rico'))
        assert copy.config_json == (await db.get(m.RecapCalibration, 'calibration')).config_json
        grant = await db.scalar(select(m.RecapStandingAuthorization).where(
            m.RecapStandingAuthorization.series_id == 'rico'))
        assert grant.policy == 'owner-authorized-members-v1' and grant.calibration_id == copy.id
        app = json.loads((await db.get(GenerationPolicy, 'app')).value_json)
        assert 'mode' not in app['features'].get('recap_video', {})
        assert app['features']['analyst']['mode'] == 'automatic'
        again = await video_scope.apply(db)
    assert not any(again[key] for key in ('policies', 'calibrated', 'authorized', 'cancelled'))


@pytest.mark.asyncio
async def test_no_matching_league_changes_nothing(maker, tmp_path, monkeypatch):
    # Mutation: switch videos off everywhere before a named league exists.
    from tests.test_recap_qualification import qualified_series
    from app.services.generation.models import GenerationPolicy
    from app.services.recap_video import video_scope
    await qualified_series(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        before = (await db.get(GenerationPolicy, 'app')).value_json
        result = await video_scope.apply(db)
        assert result['leagues'] == 0
        assert (await db.get(GenerationPolicy, 'app')).value_json == before


@pytest.mark.asyncio
async def test_a_named_league_gets_videos_for_earlier_weeks_and_others_do_not(maker, tmp_path, monkeypatch):
    # Mutation: keep holding earlier weeks for the named league, or stop holding them elsewhere.
    from tests.test_recap_qualification import qualified_series
    from app.services.generation.models import LeagueSeason, LeagueSeries
    from app.services.generation.planner import observe
    await qualified_series(maker, tmp_path, monkeypatch)
    async with maker.begin() as db:
        (await db.get(LeagueSeason, 'synthetic')).latest_week = 9
        series = await db.get(LeagueSeries, 'series')
        series.activated_at, series.activation_week = 1, 8
        payload = {'week': 3, 'season': 2026, 'episode_id': 'e'}
        held = await observe(db, series_id='series', league_id='synthetic', feature='recap_video',
            subject='recap_video:other', event='3', payload=payload)
        assert held.hold == 'historical_approval_required'
        series.name = "Ricos Roughnecks"
        free = await observe(db, series_id='series', league_id='synthetic', feature='recap_video',
            subject='recap_video:named', event='3', payload=payload)
        assert free.hold == ''


@pytest.mark.asyncio
async def test_a_media_step_on_a_yahoo_league_does_not_need_the_five_minute_proof(maker):
    # Mutation: keep the ordinary check, which stops every render on a Yahoo
    # league; or accept a member whose Yahoo sign-in is gone.
    from types import SimpleNamespace
    from app.db.models import LeagueMembership, User, YahooConnection, YahooLeagueGrant
    from app.services.recap_video.workflow import require_media_actor
    monkeypatch_email = 'owner@example.com'
    async with maker.begin() as db:
        user = await db.scalar(select(User).limit(1))
        if not user:
            user = User(email=monkeypatch_email, google_sub='sub-media', is_admin=True)
            db.add(user)
            await db.flush()
        db.add(LeagueMembership(user_id=user.id, league_id='470.l.9'))
        db.add(YahooConnection(user_id=user.id, status='connected', generation='g2', sealed_tokens='x', expires_at=1))
        db.add(YahooLeagueGrant(user_id=user.id, league_id='470.l.9', generation='g2', expires_at=1))
        uid = user.id
    job = SimpleNamespace(kind='media_preflight', actor_id=uid, league_id='470.l.9', connection_generation='g1')
    async with maker.begin() as db:
        await require_media_actor(db, job)
        (await db.get(YahooConnection, uid)).status = 'reconnect'
        with pytest.raises(Held, match='provider_grant_changed'):
            await require_media_actor(db, job)
