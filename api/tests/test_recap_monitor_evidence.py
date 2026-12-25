import json

import pytest


def test_completion_requires_full_inventory_and_defers_unfinished_games():
    # Mutation: treat empty/truncated scoreboard or HTTP success as week complete.
    from app.services.recap_monitor.evidence import game_gate
    expected = [dict(event_id='a', week=7, home='H', away='A', kickoff='2026-10-27T00:00:00Z')]
    assert game_gate(expected, [], 100)['status'] == 'help'
    live = [{**expected[0], 'completed': False, 'status': 'STATUS_IN_PROGRESS'}]
    assert game_gate(expected, live, 100)['status'] == 'waiting'
    assert game_gate(expected, [{**live[0], 'completed': True, 'status': 'STATUS_FINAL'}], 100)['status'] == 'ready'


@pytest.mark.asyncio
async def test_success_without_delivered_reviewed_article_is_not_publication(maker, tmp_path):
    # Mutation: consider succeeded job sufficient; results packets count as prose.
    from app.services.recap_monitor.evidence import publication_proof
    from app.services.generation.models import GenerationOperation
    async with maker.begin() as db:
        db.add(GenerationOperation(id='job', kind='generation', feature='analyst', league_id='league',
            series_id='series', state='succeeded', payload_json=json.dumps(dict(season=2026, week=7))))
    async with maker() as db:
        assert not await publication_proof(db, tmp_path, 'league', 2026, 7)


@pytest.mark.asyncio
async def test_complete_reviewed_article_needs_delivery_and_current_archive(maker, tmp_path, monkeypatch):
    # Mutation: ignore undelivered outbox, reject all corrected archive editions, or accept a mismatching archive.
    from app.services.analyst_store import AnalystEdition, AnalystStore
    from app.services.generation.models import GenerationOperation, ContentArtifact, ArtifactHead, ProviderAttempt, GenerationOutbox
    from app.services.generation.store import digest
    from app.services.recap_monitor.evidence import publication_proof
    monkeypatch.setenv('TRADE_GRADER_CACHE_DIR', str(tmp_path))
    edition = AnalystEdition(season=2026, week=7, league_name='Synthetic', generated_at='2026-10-27T10:00:00Z',
        model='synthetic', markdown='Reviewed article.', facts={}).model_dump()
    AnalystStore(tmp_path).save('league', edition)
    async with maker.begin() as db:
        db.add(GenerationOperation(id='job', kind='generation', feature='analyst', league_id='league',
            state='succeeded', artifact_id='artifact', calls=2, max_calls=4))
        db.add(ContentArtifact(id='artifact', operation_id='job', series_id='series', league_id='league',
            feature='analyst', subject='subject', revision=1, payload_json=json.dumps(edition), digest=digest(edition), provenance='managed'))
        db.add(ArtifactHead(subject='subject', artifact_id='artifact', revision=1))
        db.add(GenerationOutbox(id='outbox', key='artifact:artifact', kind='artifact', payload_json='{}', delivered=False))
        db.add(ProviderAttempt(id='review', operation_id='job', stage=2, generation=1, request_digest='x', request_json='{}', model='synthetic',
            state='received', usage_state='known', receipt_json=json.dumps({'body': {'content': [{'type':'tool_use', 'name':'submit_recap_review', 'input':{'approved':True}}]}})))
    async with maker.begin() as db:
        assert not await publication_proof(db, tmp_path, 'league', 2026, 7)
        (await db.get(GenerationOutbox, 'outbox')).delivered = True
    async with maker() as db:
        assert (await publication_proof(db, tmp_path, 'league', 2026, 7))['delivered']
