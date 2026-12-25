import asyncio
import pytest
from sqlalchemy import func, select
from tests.test_generation_postgres import pgmaker  # noqa: F401
from tests.test_recap_workflow import seed_media, fence
from app.services.generation.store import Held
from app.services.generation.models import stamp
from app.services.generation.recap_models import RecapStage,RecapProviderAttempt
from app.services.recap_video import workflow


@pytest.mark.asyncio
async def test_exact_recovery_request_has_one_original_worker_claim(pgmaker,tmp_path,monkeypatch):
    # Mutation: wrong worker can recover arbitrary attempts, or duplicate polling starts competing recovery work.
    from app.services.recap_video.recovery import enqueue_recovery,claim_recovery
    ident,_=await seed_media(pgmaker,tmp_path,monkeypatch,'narrate')
    async with pgmaker.begin() as db:
        lease=await workflow.claim_stage(db,'original-worker',{'narrate'},stamp())
        sent=await workflow.authorize_dispatch(db,**fence(lease),worker_id='original-worker')
        await workflow.persist_identity(db,sent['attempt_id'],{'history_item_id':'synthetic-history','request_id':'synthetic-request'},worker_id='original-worker')
        (await db.get(RecapProviderAttempt,sent['attempt_id'])).state='unknown'
        row=await enqueue_recovery(db,sent['attempt_id'],actor_id='owner',reason='Retrieve exact saved result')
        recovery_id=row.id
    async def claim(worker):
        async with pgmaker.begin() as db:return await claim_recovery(db,worker,stamp())
    assert await claim('another-worker') is None
    values=await asyncio.gather(*(claim('original-worker') for _ in range(8)))
    selected=[value for value in values if value]
    assert len(selected)==1 and selected[0]['recovery_id']==recovery_id and selected[0]['attempt_id']==sent['attempt_id']


@pytest.mark.asyncio
async def test_0018_migration_preserves_stage_receipt_and_publication_defaults(pgmaker,tmp_path,monkeypatch):
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text
    from app.services.generation import recap_models as models
    from app.services.generation.store import data
    ident,stage_id=await seed_media(pgmaker,tmp_path,monkeypatch,'narrate')
    async with pgmaker() as db:
        before=data(await db.get(RecapStage,stage_id))
    path=Path(__file__).parents[1]/'migrations/versions/0018_recap_qualification.py'
    spec=importlib.util.spec_from_file_location('qualification_migration',path)
    migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
    async with pgmaker.kw['bind'].begin() as connection:
        def upgrade(conn):
            for model in (models.RecapRecoveryRequest,models.RecapAttention,models.RecapRecovery,models.RecapDependency,
                    models.RecapStandingAuthorization,models.RecapQualificationReview,models.RecapCalibration):
                model.__table__.drop(conn)
            conn.execute(text('ALTER TABLE recap_stages DROP CONSTRAINT uq_recap_stage'))
            conn.execute(text('ALTER TABLE recap_stages DROP COLUMN execution_revision'))
            conn.execute(text('ALTER TABLE recap_stages ADD CONSTRAINT uq_recap_stage UNIQUE (episode_id,revision,kind,chunk)'))
            conn.execute(text('ALTER TABLE recap_publication_approvals DROP COLUMN authorization_kind'))
            conn.execute(text('ALTER TABLE recap_publication_approvals DROP COLUMN authorization_id'))
            with Operations.context(MigrationContext.configure(conn)):migration.upgrade()
        await connection.run_sync(upgrade)
    async with pgmaker() as db:
        assert data(await db.get(RecapStage,stage_id))==before
        assert await db.scalar(select(func.count()).select_from(models.RecapCalibration))==0
        assert await db.scalar(select(func.count()).select_from(models.RecapRecoveryRequest))==0


@pytest.mark.asyncio
@pytest.mark.parametrize('boundary',['approval','selection'])
@pytest.mark.parametrize('change',['recovery','policy'])
async def test_recovered_publication_reloads_after_storage_before_lock(pgmaker,tmp_path,monkeypatch,boundary,change):
    # Mutation: let pre-storage identity-map evidence survive a concurrent committed change.
    import json
    from tests.test_recap_qualification import reviewed_recovered_fourth
    from app.services.recap_video import qualification as q,publication as p
    from app.services.generation.models import GenerationPolicy
    from app.services.generation.store import lock_control,dump
    ident,mid,_=await reviewed_recovered_fourth(pgmaker,tmp_path,monkeypatch)
    async with pgmaker.begin() as db:proof=await q.record_standing_approval(db,ident,0,mid)
    started,release=asyncio.Event(),asyncio.Event()
    async def storage(db,*args):
        # Real verifier loads these before potentially slow object-store I/O.
        attempt=await db.get(RecapProviderAttempt,'narration-0')
        policy=await db.get(GenerationPolicy,'app')
        started.set();await release.wait()
        assert attempt is not None and policy is not None
        return {},'script'
    monkeypatch.setattr(p,'verified_media',storage)
    async def publish():
        async with pgmaker.begin() as db:
            if boundary=='approval':return await q.record_standing_approval(db,ident,0,mid)
            return await p.select_publication(db,ident,0,mid,proof)
    pending=asyncio.create_task(publish())
    await asyncio.wait_for(started.wait(),5)
    try:
        async with pgmaker.begin() as db:
            await asyncio.wait_for(lock_control(db),5)  # No storage work under the global lock.
            if change=='recovery':
                attempt=await db.get(RecapProviderAttempt,'narration-0')
                value=json.loads(attempt.recovery_receipt_json);value['audio_sha256']='changed'
                attempt.recovery_receipt_json=dump(value)
            else:
                row=await db.get(GenerationPolicy,'app')
                value=json.loads(row.value_json);value['features']['recap_video']['paused']=True;row.value_json=dump(value)
    finally:release.set()
    with pytest.raises(Held):await pending
    from app.services.generation.recap_models import RecapEpisode
    async with pgmaker() as db:assert await p.authority_for_episode(db,await db.get(RecapEpisode,ident)) is None
