"""Owner accounting regression tests. Real Lua, mocked provider; no paid I/O."""
import asyncio
import hashlib
import json
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app import owner_access as owner, owner_costs, public_usage as usage, fish_audio, main
from test_public_usage import store
from test_owner_access import owner_store, HEADERS, snapshot
from test_workflow import wav_bytes, upload


@pytest.fixture
def access(owner_store):
    marker = usage.context.set('owner')
    yield owner_store
    usage.context.reset(marker)


@pytest.mark.parametrize('model,rate', [('s2.1-pro',15), ('s2-pro',15), ('s2.1-pro-free',15), ('drama-3',50)])
def test_utf8_and_list_rate_margin(model,rate):
    import math
    text = 'Friday! 日本語 🗣'
    assert owner_costs.estimate('tts',text=text,model=model) == math.ceil(len(text.encode('utf-8'))*rate*1.25)


@pytest.mark.parametrize('seconds,cost', [(0.001,125),(1,125),(1.001,250),(5,625),(60,7500)])
def test_asr_second_rounding(seconds,cost):
    assert owner_costs.estimate('asr',seconds=seconds,model='transcribe-1-pro') == cost


@pytest.mark.parametrize('kind,args', [('tts',{'model':'unknown'}),('asr',{'seconds':0}),('asr',{'seconds':float('nan')}),('other',{})])
def test_unknown_costs_fail_closed(kind,args):
    with pytest.raises(HTTPException): owner_costs.estimate(kind,**args)


def test_public_floor_does_not_affect_owner(monkeypatch):
    monkeypatch.setenv('PUBLIC_OPERATION_RESERVE_USD','0.90')
    monkeypatch.setenv('OWNER_OPERATION_RESERVE_USD','0.90')
    assert owner_costs.estimate('tts',text='Friday',model='s2.1-pro') == 113
    assert usage.estimate('tts',text='Friday',model='s2.1-pro') == 900000


def transport(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx,'AsyncClient',lambda *a,**kw: original(transport=httpx.MockTransport(handler),**kw))


@pytest.mark.parametrize('status',[400,401,402,403,422,429,500])
def test_asr_confirmed_error_released_and_audited(access,monkeypatch,status):
    transport(monkeypatch,lambda req: httpx.Response(status))
    before = snapshot(access)
    with pytest.raises(fish_audio.FishError): asyncio.run(fish_audio.transcribe(wav_bytes(2)))
    report = asyncio.run(owner.status())
    assert report['spent_microusd'] == 0 and report['operations'] == 1
    assert report['released_unbilled_microusd'] == 250
    rid = next(iter(access.hgetall(owner.PREFIX+'ledger')))
    record = access.hgetall(owner.PREFIX+'reservation:'+rid)
    assert record['state']=='released_unbilled' and record['http_status']==str(status)
    assert record['fingerprint'] and record['created_at'] and record['updated_at']
    metadata = json.loads(record['metadata'])
    assert metadata['seconds']==2 and metadata['model']=='transcribe-1-pro'
    assert snapshot(access)==before
    # A confirmed-unbilled rejection permits an explicit retry without resetting history.
    with pytest.raises(fish_audio.FishError): asyncio.run(fish_audio.transcribe(wav_bytes(2)))
    assert asyncio.run(owner.status())['operations']==2


@pytest.mark.parametrize('failure',['timeout','bad_json','empty_text'])
def test_uncertain_outcomes_retained_and_not_retried(access,monkeypatch,failure):
    calls=[]
    def handle(req):
        calls.append(req)
        if failure=='timeout': raise httpx.ReadTimeout('mock',request=req)
        if failure=='bad_json': return httpx.Response(200,content=b'{')
        return httpx.Response(200,json={'text':''})
    transport(monkeypatch,handle)
    with pytest.raises(fish_audio.FishError): asyncio.run(fish_audio.transcribe(wav_bytes(2)))
    report=asyncio.run(owner.status())
    assert report['uncertain_microusd']==250 and report['active']==0
    assert report['settled_estimated_microusd']==0
    with pytest.raises(HTTPException) as error: asyncio.run(fish_audio.transcribe(wav_bytes(2)))
    assert error.value.status_code==409 and len(calls)==1


def test_durable_asr_cache_and_scope_invalidation(access,monkeypatch):
    calls=[]
    def handle(req): calls.append(req); return httpx.Response(200,json={'text':'Detected words'})
    transport(monkeypatch,handle)
    data=wav_bytes(2)
    assert asyncio.run(fish_audio.transcribe(data))=='Detected words'
    # Clear process session metadata: persisted cache must still work.
    main.sessions.clear()
    assert asyncio.run(fish_audio.transcribe(data))=='Detected words'
    assert len(calls)==1
    marker=owner.reuse_scope.set('changed-audio-version-or-selection')
    try: assert asyncio.run(fish_audio.transcribe(data))=='Detected words'
    finally: owner.reuse_scope.reset(marker)
    assert len(calls)==2
    assert asyncio.run(owner.status())['settled_estimated_microusd']==500


def test_voice_reuse_across_sessions_and_reference_changes(access,monkeypatch,tmp_path):
    calls=[]
    def handle(req): calls.append(req); return httpx.Response(201,json={'_id':'private-voice','state':'trained'})
    transport(monkeypatch,handle)
    ref=tmp_path/'reference.wav';ref.write_bytes(wav_bytes(2))
    first=asyncio.run(fish_audio.create_voice(ref,'session-one'))
    assert asyncio.run(fish_audio.create_voice(ref,'session-two'))==first
    assert len(calls)==1
    ref.write_bytes(wav_bytes(3))
    asyncio.run(fish_audio.create_voice(ref,'changed-reference'))
    assert len(calls)==2


def test_atomic_fingerprint_dedup_concurrency_and_original_ledger(access,monkeypatch):
    monkeypatch.setenv('OWNER_AI_CONCURRENCY','10');access.hset(owner.PREFIX+'budget','concurrency',10)
    before=snapshot(access)
    def attempt(_):
        try: return asyncio.run(owner.reserve_operation('tts',text='Friday',model='s2.1-pro',fingerprint='same'))
        except HTTPException: return None
    with ThreadPoolExecutor(max_workers=8) as pool: results=list(pool.map(attempt,range(8)))
    ids=[r for r in results if r]
    assert len(ids)==1 and access.hget(owner.PREFIX+'budget','used')=='1'
    asyncio.run(owner.finish_operation(ids[0],'completed'))
    with pytest.raises(HTTPException): asyncio.run(owner.reserve_operation('tts',text='Friday',model='s2.1-pro',fingerprint='same'))
    assert snapshot(access)==before


def test_atomic_full_workflow_preflight_and_unused_hold_release(access):
    access.hset(owner.PREFIX+'budget','budget_microusd',200100)
    async def insufficient():
        async with owner.workflow(200113): pytest.fail('Provider must not be reached')
    with pytest.raises(HTTPException): asyncio.run(insufficient())
    assert access.hget(owner.PREFIX+'budget','used')=='0'
    access.hset(owner.PREFIX+'budget','budget_microusd',300000)
    async def run():
        async with owner.workflow(200113):
            with pytest.raises(HTTPException): await owner.evaluate('preflight',cost=1,rid='other')
            async with usage.operation('voice_create'): pass
            async with usage.operation('tts',text='Friday',model='s2.1-pro'): pass
    asyncio.run(run())
    report=asyncio.run(owner.status())
    assert report['spent_microusd']==200113 and report['pending_microusd']==0
    assert access.hlen(owner.PREFIX+'workflow_holds')==0


def test_legacy_history_kept_and_cap_does_not_expand_by_environment(access,monkeypatch):
    for i in range(5):
        rid=f'{i:032x}'
        access.hset(owner.PREFIX+'ledger',rid,200000)
        access.hset(owner.PREFIX+'reservation:'+rid,mapping={'kind':'voice_create','state':'completed','reserved_microusd':200000})
    access.hset(owner.PREFIX+'budget',mapping={'used':5,'reserved_microusd':1000000})
    legacy=snapshot(access,owner.PREFIX)
    assert asyncio.run(owner.status())['historical_microusd']==1000000
    monkeypatch.setenv('OWNER_BUDGET_USD','2')
    with pytest.raises(HTTPException): asyncio.run(owner.reserve_operation('tts',text='Friday',model='s2.1-pro'))
    assert snapshot(access,owner.PREFIX)==legacy
    access.hset(owner.PREFIX+'budget','budget_microusd',2000000)
    report=asyncio.run(owner.status())
    assert report['remaining_microusd']==1000000 and report['operations']==5
    assert report['actual_charges_microusd'] is None


def test_durable_crash_hold_fails_closed(access):
    asyncio.run(owner.evaluate('preflight',cost=1000,rid='crashed-worker'))
    with pytest.raises(HTTPException): asyncio.run(owner.reserve_operation('tts',text='Friday',model='s2.1-pro'))
    assert asyncio.run(owner.status())['pending_microusd']==1000


def test_tts_retry_dedup_and_intentional_new_take(access,monkeypatch,tmp_path):
    calls=[]
    def handle(req): calls.append(req); return httpx.Response(200,content=wav_bytes(2))
    transport(monkeypatch,handle)
    ref=tmp_path/'ref.wav';ref.write_bytes(wav_bytes(2))
    async def generate(nonce,text='Friday',language=None):
        marker=owner.request_nonce.set(nonce)
        try: return await fish_audio.generate(text,ref,reference_id='voice',model='drama-3',language=language)
        finally: owner.request_nonce.reset(marker)
    asyncio.run(generate('attempt-one'))
    with pytest.raises(HTTPException): asyncio.run(generate('attempt-one'))
    asyncio.run(generate('intentional-regeneration'))
    asyncio.run(generate('attempt-one',language='es'))
    assert len(calls)==3


def test_owner_estimate_auth_read_only_and_complete_script(access,monkeypatch,tmp_path):
    monkeypatch.setattr(main,'DATA',tmp_path)
    with TestClient(main.app) as client:
        sid=upload(client).json()['session_id']
        body={'session_id':sid,'revision':0,'start':2,'end':4,'replacement_text':'Friday'}
        assert client.post('/api/owner/estimate',json=body).status_code==401
        before=snapshot(access,owner.PREFIX),snapshot(access)
        r=client.post('/api/owner/estimate',json=body,headers=HEADERS)
        assert r.status_code==200,r.text
        assert r.headers['cache-control']=='no-store'
        assert r.json()['projected_microusd']==201113
        assert (snapshot(access,owner.PREFIX),snapshot(access))==before


def test_complete_owner_adapter_two_edits_language_and_idempotent_preview(access,monkeypatch,tmp_path):
    import msgpack
    calls=[]
    def handle(req):
        calls.append(req.url.path)
        if req.url.path=='/model': return httpx.Response(201,json={'_id':'private-model','state':'trained'})
        if req.url.path=='/v1/asr': return httpx.Response(200,json={'text':"And I can't wait for you to try it!"})
        assert req.url.path=='/v1/tts'
        body=msgpack.unpackb(req.content,raw=False)
        assert body['reference_id']=='private-model'
        if req.headers['model']=='drama-3':
            assert body['language']=='es' and '<emphasis>' in body['text'] and 'emocionado' in body['text']
        else: assert req.headers['model']=='s2.1-pro' and body['text']=='Friday'
        return httpx.Response(200,content=wav_bytes(2,660))
    transport(monkeypatch,handle);monkeypatch.setattr(main,'DATA',tmp_path)
    with TestClient(main.app,headers=HEADERS) as client:
        sid=upload(client).json()['session_id']
        first={'session_id':sid,'revision':0,'start':2,'end':4,'replacement_text':'Friday','request_id':str(uuid.uuid4())}
        p=client.post('/api/preview',json=first);assert p.status_code==200,p.text
        again=client.post('/api/preview',json=first);assert again.status_code==200 and again.json()['preview_id']==p.json()['preview_id']
        edited=client.post('/api/replace',json={**first,'preview_id':p.json()['preview_id'],'mode':'correct'})
        assert edited.status_code==200,edited.text
        region={'session_id':sid,'revision':edited.json()['revision'],'start':6,'end':8}
        detected=client.post('/api/transcribe',json=region);assert detected.status_code==200,detected.text
        assert client.post('/api/transcribe',json=region).json()['cached']
        second={**region,'mode':'delivery','replacement_text':'Estoy emocionado','segment_text':detected.json()['text'],
                'translated_text':'Estoy <emphasis>emocionado</emphasis>','language':'es','direction':'naturally excited', 'request_id':str(uuid.uuid4())}
        p=client.post('/api/preview',json=second);assert p.status_code==200,p.text
        edited=client.post('/api/replace',json={**region,'mode':'delivery','preview_id':p.json()['preview_id']})
        assert edited.status_code==200 and edited.json()['edit_count']==2
        assert client.get('/api/audio/'+sid+'?version=original').content!=client.get('/api/audio/'+sid).content
        undone=client.post('/api/undo/'+sid,json={'revision':edited.json()['revision']});assert undone.status_code==200
        redone=client.post('/api/redo/'+sid,json={'revision':undone.json()['revision']});assert redone.status_code==200
        assert client.get('/api/export/'+sid).content[:3]==b'ID3'
    assert calls==['/model','/v1/tts','/v1/asr','/v1/tts']
    report=asyncio.run(owner.status());assert report['operations']==4 and report['pending_microusd']==0
    assert report['spent_microusd']<210000


def test_operator_only_releases_unused_workflow_hold(access):
    from manage_owner_usage import manage
    rid='a'*32
    asyncio.run(owner.evaluate('preflight',cost=1000,rid=rid))
    assert asyncio.run(manage('resolve-workflow',rid))=='disable_budget_first'
    asyncio.run(manage('disable'))
    assert asyncio.run(manage('resolve-workflow',rid))=='unused_workflow_hold_released'
    assert access.hget(owner.PREFIX+'resolved_workflows',rid)=='1000'
    assert asyncio.run(owner.status())['spent_microusd']==0


def test_operator_resolved_new_operation_stays_uncertain_not_historical(access):
    from manage_owner_usage import manage
    rid=asyncio.run(owner.reserve_operation('tts',text='Friday',model='s2.1-pro'))
    asyncio.run(manage('disable'))
    assert asyncio.run(manage('resolve',rid))=='finished'
    report=asyncio.run(owner.status())
    assert report['historical_microusd']==0
    assert report['uncertain_microusd']==113
    assert report['spent_microusd']==113 and report['active']==0
