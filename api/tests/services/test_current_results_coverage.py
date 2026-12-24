from copy import deepcopy

from ._grader_fixtures import _v2_entry
from .test_historical_results_coverage import covered


def prepared():
    entry = _v2_entry(capabilities={"format": "dynasty"})
    support = covered(entry)
    entry.league_id = 'old'
    entry.league_season_by_id = {'old': 2026, 'excluded': 2023}
    entry.chain[0].update(season=2026, status='in_season')
    support['league_season_by_id'] = entry.league_season_by_id
    support['verified_result_seasons'] = [2026]
    entry.current_rating_verification = {'status': 'ready', 'format': 'dynasty'}
    entry.season_rating_inputs = {'2023': {'requires_results_coverage': True}}
    return entry, support


def policy(entry, support):
    from app.services.historical_results_coverage import make_coverage
    return make_coverage(entry, support, 2026, verified_by='fixture', evidence_sha256='a' * 64)


def test_current_provisional_filters_results_preserves_assets_and_history():
    from app.services.current_results_coverage import apply_current_results
    from app.services.season_ratings import rating_scope, scoped_rating_entry

    entry, support = prepared()
    original = deepcopy(entry.season_records)
    assets = deepcopy(entry.outlook_signals)
    apply_current_results(entry, support, policy(entry, support).model_dump(mode='json'))
    scope = rating_scope(entry, 'all')
    assert scope['status'] == 'provisional'
    assert scope['included_seasons'] == [2026]
    assert scope['excluded_seasons'][0]['season'] == 2023
    scoped = scoped_rating_entry(entry, 'all')
    assert set(scoped.season_records) == {'2026'}
    assert scoped.outlook_signals == assets
    assert entry.season_records == original
    assert scoped.outcome_signals != entry.outcome_signals
    from app.services.season_ratings import build_season_rating_inputs
    entry.season_rating_inputs = build_season_rating_inputs(entry, support)
    assert rating_scope(entry, 2026)['status'] == 'provisional'
    assert rating_scope(entry, 2026)['excluded_seasons'] == scope['excluded_seasons']
    assert scoped_rating_entry(entry, 2026).outcome_signals == scoped.outcome_signals
    entry.current_rating_verification['status'] = 'unavailable'
    entry.current_rating_verification['reason'] = 'Missing current prices'
    assert rating_scope(entry, 'all')['status'] == 'unavailable'


def test_changed_or_missing_receipt_cannot_publish_current_provisional():
    from app.services.current_results_coverage import apply_current_results
    from app.services.season_ratings import rating_scope

    entry, support = prepared()
    apply_current_results(entry, support, policy(entry, support).model_dump(mode='json'))
    entry.owner_identity_version = 'changed'
    assert rating_scope(entry, 'all')['status'] == 'unavailable'
    entry.owner_identity_version = ''
    entry.current_rating_verification.pop('results_snapshot')
    assert rating_scope(entry, 'all')['status'] == 'unavailable'


def test_provisional_keeper_does_not_rank_former_owner_zero_asset_defaults():
    from app.services.current_results_coverage import apply_current_results
    from app.services.season_ratings import scoped_rating_entry

    entry, support = prepared()
    entry.roster_to_user_by_league['old'] = {1: 'u1'}
    entry.outlook_signals['u2'] = {'roster_value_share': 0, 'young_core_share': 0, 'draft_capital': 0}
    apply_current_results(entry, support, policy(entry, support).model_dump(mode='json'))
    scoped = scoped_rating_entry(entry, 'all')
    assert set(scoped.owners) == {'u1'}
    assert 'u2' in entry.owners


def test_vacant_team_assets_support_both_pick_and_results_receipts():
    # Mutation: hash None/string asset keys directly in the Results receipt.
    import json

    from app.services.current_results_coverage import (
        apply_current_results,
        current_results,
    )
    from app.services.full_player_pick_values import (
        bind_pick_valuation,
        current_pick_valuation,
    )
    from app.services.season_ratings import rating_scope

    from .test_full_player_pick_values import build, inputs

    entry, support = prepared()
    league, draft, picks, prices = inputs()
    league.league_id = draft['league_id'] = entry.league_id
    entry.capabilities['format'] = 'keeper'
    entry.current_rating_verification['format'] = 'keeper'
    entry.current_rating_verification['pick_valuation'] = build(league, draft, picks, prices)['full_player_pick_valuation']
    entry.outlook_signals[None] = {'roster_value': 2500, 'draft_capital': 0}
    bind_pick_valuation(entry)
    apply_current_results(entry, support, policy(entry, support).model_dump(mode='json'))
    assert rating_scope(entry, 'all')['status'] == 'provisional'
    entry.outlook_signals = json.loads(json.dumps(entry.outlook_signals))
    assert current_results(entry)
    assert current_pick_valuation(entry)
    assert rating_scope(entry, 'all')['status'] == 'provisional'


def with_finished_season(entry, support):
    """A finished, included 2025 season: one win and one median win for u1 each week."""
    entry.league_season_by_id['prior'] = 2025
    entry.roster_to_user_by_league['prior'] = {1: 'u1', 2: 'u2'}
    entry.chain.append({'league_id': 'prior', 'season': 2025, 'format': 'dynasty', 'status': 'complete'})
    support['playoff_week_start_by_league']['prior'] = 15
    support['verified_result_seasons'] = [2025, 2026]
    for week in range(1, 15):
        support['matchups']['prior', week, 1] = {'team_points': 100.0, 'opponent_points': 90.0, 'opponent_roster_id': 2}
        support['matchups']['prior', week, 2] = {'team_points': 90.0, 'opponent_points': 100.0, 'opponent_roster_id': 1}
    support['median_game_by_league'] = {'prior': True}
    support.setdefault('roster_records_by_league', {})['prior'] = {
        '1': {'wins': 28, 'losses': 0, 'ties': 0, 'points_for': 1400.0, 'points_against': 1260.0},
        '2': {'wins': 0, 'losses': 28, 'ties': 0, 'points_for': 1260.0, 'points_against': 1400.0}}
    support.setdefault('winners_bracket_by_league', {})['prior'] = [
        {'m': 1, 'r': 1, 'p': 1, 't1': 1, 't2': 2, 'w': 1, 'l': 2}]


def test_a_new_week_does_not_take_the_current_rating_away():
    # Production: every refresh of four leagues said the source had changed,
    # because the current season's own new scores are part of the digest.
    from app.services.current_results_coverage import apply_current_results
    from app.services.season_ratings import rating_scope

    entry, support = prepared()
    with_finished_season(entry, support)
    saved = policy(entry, support).model_dump(mode='json')
    support['matchups']['old', 1, 1]['team_points'] += 7
    apply_current_results(entry, support, saved)
    scope = rating_scope(entry, 'all')
    assert scope['status'] == 'provisional'
    assert scope['included_seasons'] == [2025, 2026]
    assert scope['excluded_seasons'][0]['season'] == 2023


def test_a_changed_finished_season_or_owner_still_needs_review():
    import pytest

    from app.services.current_results_coverage import apply_current_results

    for change in ('result', 'title', 'owner', 'history'):
        entry, support = prepared()
        with_finished_season(entry, support)
        saved = policy(entry, support).model_dump(mode='json')
        if change == 'result':
            support['matchups']['prior', 3, 1]['team_points'] = 1.0
        elif change == 'title':
            support['winners_bracket_by_league']['prior'][0].update(w=None, l=None)
        elif change == 'owner':
            entry.owner_identity_version = 'changed'
        else:
            entry.league_season_by_id['older'] = 2022
        with pytest.raises(ValueError, match='2025' if change in ('result', 'title') else 'identity changed'):
            apply_current_results(entry, support, saved)
