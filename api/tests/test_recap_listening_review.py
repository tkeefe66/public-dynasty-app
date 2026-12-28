import copy
import pytest
from tests.test_recap_audio import transcript
from media.reviewed_speech import review_digest, review_speech


def fixture():
    script={'segments':[{'id':'s','text':'Jaxon won by fourteen points.', 'spoken_numbers':[{'spoken':'fourteen'}]}]}
    raw=transcript('Jackson won by fourteen points.')
    raw['words'][3]['probability']=.6
    review={'version':'human-listening-v1','script_digest':review_digest(script),'transcript_digest':review_digest(raw),
        'edits':[{'start':0,'end':1,'before':'Jackson','after':'Jaxon'}],
        'listening_evidence':'a'*64,'approved_issues':['content_mismatch','speech_confidence_low']}
    return script,raw,review


def test_review_preserves_original_audio_evidence_and_word_timing():
    # Mutation: reviewed spelling is ignored or overwrites original ASR confidence/timing.
    script,raw,review=fixture(); original=copy.deepcopy(raw)
    result=review_speech(script,raw,review=review)
    assert result['passed'] and result['verifier_revision']=='human-listening-v1'
    assert raw==original
    assert result['timeline_transcript']['words'][0]['word']=='Jaxon'
    assert result['timeline_transcript']['words'][3]['probability']==.6
    assert result['timeline_transcript']['words'][0]['start']==raw['words'][0]['start']
    assert not review_speech(script,raw)['passed']


@pytest.mark.parametrize('change',['script','transcript','evidence','number','result'])
def test_review_cannot_transfer_or_waive_semantic_errors(change):
    # Mutation: an old listening approval or a critical semantic mismatch can pass.
    script,raw,review=fixture()
    if change=='script': script['segments'][0]['text']='Jaxon lost by fourteen points.'
    if change=='transcript': raw['words'][0]['end']+=.01
    if change=='evidence': review['listening_evidence']=''
    if change in ('number','result'):
        raw=transcript('Jackson '+('lost' if change=='result' else 'won')+' by '+('forty' if change=='number' else 'fourteen')+' points.')
        review['transcript_digest']=review_digest(raw)
    with pytest.raises(ValueError): review_speech(script,raw,review=review)


def test_multiword_review_retains_outer_timestamps_and_requires_complete_alignment():
    # Mutation: merging word spans invents times or permits omitted content.
    script={'segments':[{'id':'s','text':'Smith Njigba won.'}]};raw=transcript('Smith and Jigba won.')
    review={'version':'human-listening-v1','script_digest':review_digest(script),'transcript_digest':review_digest(raw),
        'edits':[{'start':1,'end':3,'before':'and Jigba','after':'Njigba'}],
        'listening_evidence':'b'*64,'approved_issues':['content_mismatch']}
    result=review_speech(script,raw,review=review)
    assert result['passed']
    assert result['timeline_transcript']['words'][1]['start']==raw['words'][1]['start']
    assert result['timeline_transcript']['words'][1]['end']==raw['words'][2]['end']
    review['edits'][0]['after']=''
    with pytest.raises(ValueError): review_speech(script,raw,review=review)


@pytest.mark.asyncio
async def test_api_review_is_bound_to_assets_input_and_admin(maker,monkeypatch):
    # Mutation: worker-embedded review or changed audio acquires listening authority.
    from app.services.recap_video import listening
    from app.services.generation.recap_models import RecapStage,RecapAsset,RecapRecovery
    from app.services.generation.store import dump,Held,digest
    async def admin(db,actor):
        if actor!='owner': raise Held('admin_permission_removed')
    monkeypatch.setattr(listening,'require_admin_actor',admin)
    async with maker.begin() as db:
        stage=RecapStage(id='speech',episode_id='episode',revision=1,kind='speech_check',script_id='script',operation_id='job',
            input_json='{}',input_digest='input',policy_digest='policy',generation=1,result_json=dump({'report':{'transcript_asset_id':'raw','audio_asset_ids':['audio']}}))
        db.add(stage)
        for ident in ('raw','audio'):
            db.add(RecapAsset(id=ident,stage_id='speech' if ident=='raw' else 'narration',generation=1,digest=ident,size=10,media_type='application/json',storage_key=ident))
        await db.flush()
        assert await listening.approved_review(db,stage) is None
        proof=RecapRecovery(episode_id='episode',stage_id='speech',action='human_listening_approved',actor_id='owner',reason='Heard exact saved recording',
            before_json=dump({'binding':await listening.binding(db,stage),'review':{'exact':'review'}}))
        db.add(proof);await db.flush()
        stage.evidence_json=dump({'listening_review_digest':digest({'exact':'review'})})
        assert await listening.approved_review(db,stage)=={'exact':'review'}
        asset=await db.get(RecapAsset,'audio');asset.digest='different'
        with pytest.raises(Held,match='listening_recording_changed'): await listening.approved_review(db,stage)
        asset.digest='audio';proof.actor_id='worker'
        with pytest.raises(Held,match='admin_permission_removed'): await listening.approved_review(db,stage)


@pytest.mark.asyncio
async def test_held_review_adopts_previous_generation_without_changing_original(maker,monkeypatch):
    from app.services.recap_video import listening,workflow,rendering,elevenlabs,storage
    from app.services.generation.recap_models import RecapStage,RecapAsset,RecapRecovery
    from app.services.generation.store import dump,digest,Held
    import json,hashlib
    script,raw,review=fixture();payload=dump(raw).encode();sha=hashlib.sha256(payload).hexdigest()
    async def noop(*args,**kwargs): pass
    monkeypatch.setattr(listening,'require_admin_actor',noop)
    monkeypatch.setattr(listening,'lock_control',noop)
    monkeypatch.setattr(workflow,'_current',noop)
    objects={'raw':payload}
    class Store:
        def read_range(self,key,start,end): return objects[key][start:end+1]
        def put_verified(self,key,data,checksum):
            storage.valid_key(key)
            assert key not in objects and hashlib.sha256(data).hexdigest()==checksum
            objects[key]=data
    monkeypatch.setattr(storage,'configured_store',Store)
    monkeypatch.setattr(rendering,'configured_store',Store)
    async def validate(db,stage,result):
        asset,data=await rendering.read(db,result['report']['transcript_asset_id'],stage=stage)
        assert data==payload and asset.generation==2
        assert await listening.approved_review(db,stage)==review
    monkeypatch.setattr(elevenlabs,'validate_speech',validate)
    async with maker.begin() as db:
        result={'asset_ids':['raw'],'report':{'transcript_asset_id':'raw','audio_asset_ids':[]}}
        stage=RecapStage(id='held',episode_id='episode',revision=1,kind='speech_check',script_id='script',operation_id='job',
            input_json=dump({'script':script,'speech_review':{'aliases':{}}}),input_digest='input',policy_digest='policy',
            generation=2,state='held',result_json=dump(result))
        original=RecapAsset(id='raw',stage_id=stage.id,generation=1,digest=sha,size=len(payload),media_type='application/json',storage_key='raw')
        db.add_all([stage,original]);await db.flush()
        with pytest.raises(Held,match='listening_transcript_changed'): await listening.binding(db,stage)
        bound=await listening.binding(db,stage,allow_fenced=True)
        await listening.approve_listening(db,stage_id=stage.id,expected_binding_digest=digest(bound),review=review,actor_id='owner',reason='Approved saved audio')
        assert stage.state=='succeeded' and original.generation==1 and objects['raw']==payload
        assert json.loads(stage.result_json)['asset_ids']!=['raw']
        from sqlalchemy import select
        proof=json.loads((await db.scalar(select(RecapRecovery).where(RecapRecovery.stage_id==stage.id))).before_json)
        assert proof['original_result']==result and proof['original_binding']==bound


@pytest.mark.asyncio
@pytest.mark.parametrize('waiting', ['input_revision_required', 'speech_not_settled'])  # The second: an older matcher refused it.
@pytest.mark.parametrize('heard,settled', [('Jackson won by fourteen points.', True), ('Jackson won by forty points.', False)])
async def test_a_held_speech_check_is_settled_by_the_app(maker,monkeypatch,caplog,heard,settled,waiting):
    # Mutation: leave it for an administrator, or record the app's match as a person listening.
    import hashlib,json
    from sqlalchemy import select
    from app.services.recap_video import elevenlabs,listening,rendering,storage,workflow
    from app.services.recap_video.speech_match import VERIFIER
    from app.services.generation.recap_models import RecapStage,RecapAsset,RecapRecovery
    from app.services.generation.store import dump
    from app.services.recap_video.audio import MODEL_REVISION,MODEL_SHA256
    script,_,_=fixture();raw={**transcript(heard),'model_revision':MODEL_REVISION,'model_sha256':MODEL_SHA256['model.bin']};payload=dump(raw).encode();sha=hashlib.sha256(payload).hexdigest()
    async def noop(*args,**kwargs): pass
    async def bound(*args): return {'aliases':{}}
    monkeypatch.setattr(listening,'lock_control',noop)
    monkeypatch.setattr(workflow,'_current',noop)
    monkeypatch.setattr('app.services.recap_video.speech_reviews.validate_binding',bound)
    monkeypatch.setattr(elevenlabs,'validate_binding',bound,raising=False)
    objects={'raw':payload}
    class Store:
        def read_range(self,key,start,end): return objects[key][start:end+1]
        def put_verified(self,key,data,checksum): objects[key]=data
    monkeypatch.setattr(storage,'configured_store',Store)
    monkeypatch.setattr(rendering,'configured_store',Store)
    monkeypatch.setattr(elevenlabs,'configured_store',Store,raising=False)
    async with maker.begin() as db:
        narration=RecapStage(id='voice',episode_id='episode',revision=1,kind='narrate',script_id='script',operation_id='job',
            input_json='{}',input_digest='voice',policy_digest='policy',state='succeeded',result_json=dump({'asset_ids':['audio']}))
        stage=RecapStage(id='held',episode_id='episode',revision=2,kind='speech_check',script_id='script',operation_id='job',
            input_json=dump({'script':script,'claims':{'owners':[{'id':'a','name':'Jaxon'}]},'speech_review':{'aliases':{}}}),
            input_digest='input',policy_digest='policy',predecessor_id='voice',generation=2,state='held',reason=waiting,
            result_json=dump({'status':'input_failure','asset_ids':['raw'],'report':{'transcript_asset_id':'raw','audio_asset_ids':['audio'],'issues':[]}}))
        db.add_all([narration,stage,
            RecapAsset(id='audio',stage_id='voice',generation=1,digest='a',size=1,media_type='audio/mpeg',storage_key='audio'),
            RecapAsset(id='raw',stage_id='held',generation=1,digest=sha,size=len(payload),media_type='application/json',storage_key='raw')])
    await listening.settle_held_speech(maker)
    await listening.settle_held_speech(maker)  # A second tick changes nothing.
    async with maker() as db:
        stage=await db.get(RecapStage,'held')
        proofs=(await db.scalars(select(RecapRecovery))).all()
        if settled:
            assert stage.state=='succeeded' and [p.action for p in proofs]==[listening.AUTOMATIC]
            assert json.loads(stage.evidence_json)['verifier_revision']==VERIFIER
            assert await listening.approved_review(db,stage) is None
            identity=json.loads(stage.result_json)['asset_ids'][0]
            saved=json.loads(objects[(await db.get(RecapAsset,identity)).storage_key])
            assert saved['text']=='Jaxon won by fourteen points.' and objects['raw']==payload
            assert json.loads(proofs[0].before_json)['original_binding']['transcript'][0]=='raw'
        else:
            assert (stage.state,stage.reason,proofs)==('held',listening.NOT_SETTLED,[])
            assert caplog.text.count('recap speech not settled')==1 and "script='14'" in caplog.text
