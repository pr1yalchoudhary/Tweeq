"""Owner authentication, real Lua accounting, and mocked audio workflow; no provider I/O."""
import asyncio
import hashlib
import secrets
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock

import fakeredis
import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app import main, public_usage as usage, owner_access as owner, fish_audio
from app.sessions import sessions, previews
from test_public_usage import store, visitor, run
from test_workflow import upload, wav_bytes
from manage_owner_usage import manage

TOKEN = 'owner-test-token-' + 'x' * 43
HEADERS = {'Authorization': 'Bearer ' + TOKEN, 'X-Owner-Mode': 'true'}


@pytest.fixture
def owner_store(store, monkeypatch):
    monkeypatch.setenv('OWNER_ACCESS_TOKEN_SHA256', hashlib.sha256(TOKEN.encode()).hexdigest())
    monkeypatch.setenv('OWNER_AI_ENABLED', 'true')
    monkeypatch.setenv('OWNER_COST_REVIEWED', 'true')
    monkeypatch.setenv('OWNER_BUDGET_USD', '1')
    assert asyncio.run(manage('initialize')) == 'initialized_disabled'
    assert asyncio.run(manage('enable')) == 'updated'
    yield store
    sessions.clear(); previews.clear()


def snapshot(redis, prefix=usage.PREFIX):
    return {key: redis.dump(key) for key in redis.scan_iter(prefix + '*')}


def owner_operation(kind='voice_create', fail=False):
    async def invoke():
        marker = usage.context.set('owner')
        try:
            async with usage.operation(kind):
                if fail: raise TimeoutError('mock failure')
        finally: usage.context.reset(marker)
    return asyncio.run(invoke())


@pytest.mark.parametrize('headers', [{}, {'X-Owner-Mode': 'true'}, {'X-Owner-Mode': 'true', 'Authorization': 'Bearer wrong'}, {'Authorization': 'Bearer '+TOKEN}, {'X-Owner-Mode': 'false', 'Authorization': 'Bearer '+TOKEN}])
def test_owner_status_cannot_be_accessed_by_flags_or_invalid_credentials(owner_store, headers):
    before = snapshot(owner_store)
    with TestClient(main.app) as client:
        assert client.get('/api/owner/status', headers=headers).status_code == 401
        if 'X-Owner-Mode' in headers:
            assert client.post('/api/preview', json={}, headers=headers).status_code == 401
    assert snapshot(owner_store) == before
    assert owner_store.hget(owner.PREFIX+'budget', 'used') == '0'


def test_owner_hash_never_returned_and_status_does_not_mutate_counters(owner_store):
    before = snapshot(owner_store), snapshot(owner_store, owner.PREFIX)
    with TestClient(main.app) as client:
        response = client.get('/api/owner/status', headers=HEADERS)
        assert response.status_code == 200
        assert response.json()['mode'] == 'owner'
        assert TOKEN not in response.text
        assert hashlib.sha256(TOKEN.encode()).hexdigest() not in response.text
        assert response.headers['cache-control'] == 'no-store'
    assert (snapshot(owner_store), snapshot(owner_store, owner.PREFIX)) == before


def test_public_limits_still_apply_and_diagnostics_distinguish_network_from_visitor(owner_store):
    # Fill this network through actual public reservations.
    from starlette.requests import Request
    ip = usage.ip_key(Request({'type':'http', 'client':('192.0.2.70',123), 'headers':[]}))
    token = visitor(ip)
    run('reserve', token, ip); run('reserve', token, ip)
    before = snapshot(owner_store)
    with TestClient(main.app, client=('192.0.2.70',123)) as client:
        response = client.post('/api/public/session', json={})
        assert response.status_code == 429
        assert response.headers['x-tweeq-usage-restriction'] == 'ip'
        response = client.get('/api/owner/status', headers={**HEADERS, 'X-Visitor-Session':token})
        diag = response.json()['public_diagnostics']
        assert diag['network_used'] == 2 and diag['visitor_used'] == 2
        assert 'network_operations' in diag['blockers'] and 'visitor_operations' in diag['blockers']
    owner_operation()
    assert snapshot(owner_store) == before


def test_independent_owner_cap_concurrency_failures_and_restart_persistence(owner_store, monkeypatch):
    owner_store.hset(owner.PREFIX+'budget', 'budget_microusd', 400000)
    with pytest.raises(TimeoutError): owner_operation(fail=True)
    owner_operation()
    with pytest.raises(HTTPException) as error: owner_operation()
    assert error.value.status_code == 429 and 'spending cap' in error.value.detail
    assert owner_store.hget(owner.PREFIX+'budget', 'reserved_microusd') == '400000'
    assert owner_store.hget(owner.PREFIX+'budget', 'active') == '0'
    second = fakeredis.FakeRedis(connection_pool=owner_store.connection_pool, decode_responses=True)
    async def command(*args): return second.execute_command(*args)
    monkeypatch.setattr(usage, 'command', command)
    assert asyncio.run(owner.status())['spent_microusd'] == 400000
    assert owner_store.ttl(owner.PREFIX+'ledger') == -1
    assert asyncio.run(manage('initialize')) == 'already_initialized'
    monkeypatch.setenv('OWNER_BUDGET_USD','4')
    with pytest.raises(HTTPException): owner_operation()  # Environment cannot expand persisted cap.
    assert asyncio.run(manage('configure')) == 'disable_budget_first'
    assert asyncio.run(manage('disable')) == 'updated'
    assert asyncio.run(manage('configure')) == 'limits_updated_counters_preserved'
    assert owner_store.hget(owner.PREFIX+'budget', 'reserved_microusd') == '400000'


def test_concurrent_owner_reservations_and_interrupted_pending_slot(owner_store, monkeypatch):
    async def reserve(): return await owner.reserve_operation('voice_create')
    def attempt(_):
        try: return asyncio.run(reserve())
        except HTTPException: return None
    with ThreadPoolExecutor(max_workers=8) as pool: ids = list(pool.map(attempt,range(8)))
    ids = [rid for rid in ids if rid]
    assert len(ids) == 1
    assert owner_store.hget(owner.PREFIX+'budget','active') == '1'
    # Simulate a restarted worker while the prior reservation remains pending.
    with pytest.raises(HTTPException) as error: asyncio.run(reserve())
    assert error.value.status_code == 429
    assert asyncio.run(manage('resolve',ids[0])) == 'disable_budget_first'
    asyncio.run(manage('disable'))
    assert asyncio.run(manage('resolve',ids[0])) == 'finished'
    assert owner_store.hget(owner.PREFIX+'budget','reserved_microusd') == '200000'


@pytest.mark.parametrize('failure', ['disabled','review','storage','corrupt'])
def test_owner_fail_closed_before_any_provider_request(owner_store, monkeypatch, failure):
    if failure=='disabled': monkeypatch.setenv('OWNER_AI_ENABLED','false')
    if failure=='review': monkeypatch.setenv('OWNER_COST_REVIEWED','false')
    if failure=='storage':
        async def broken(*args): raise HTTPException(503,'storage offline')
        monkeypatch.setattr(usage,'command',broken)
    if failure=='corrupt': owner_store.hset(owner.PREFIX+'budget','reserved_microusd',1)
    calls=[]
    async def invoke():
        marker=usage.context.set('owner')
        try:
            async with usage.operation('voice_create'): calls.append('provider')
        finally: usage.context.reset(marker)
    with pytest.raises(HTTPException): asyncio.run(invoke())
    assert calls==[]


def test_owner_bypasses_exhausted_public_budget_without_mutating_it(owner_store, monkeypatch, tmp_path):
    for n in range(10):
        network='network'+str(n); token=visitor(network); run('reserve',token,network)
    before=snapshot(owner_store)
    monkeypatch.setenv('PUBLIC_AI_ENABLED','false') # Owner has an independent emergency switch.
    monkeypatch.setattr(main,'DATA',tmp_path)
    monkeypatch.setenv('OWNER_BUDGET_USD','4')
    owner_store.hset(owner.PREFIX+'budget','budget_microusd',4000000)
    async def voice(*args):
        async with usage.operation('voice_create'): return {'id':'mock-private-voice','state':'trained'}
    async def generate(text, *args, **kwargs):
        async with usage.operation('tts',text=text,model=kwargs.get('model',fish_audio.correction_model())): return wav_bytes(2)
    async def transcribe(*args):
        async with usage.operation('asr',seconds=5): return "I can't wait for you to try it!"
    monkeypatch.setattr(fish_audio,'create_voice',voice)
    monkeypatch.setattr(fish_audio,'generate',generate)
    monkeypatch.setattr(fish_audio,'transcribe',transcribe)
    with TestClient(main.app) as client:
        client.headers.update(HEADERS)
        sid=upload(client).json()['session_id']
        first=client.post('/api/preview',json={'session_id':sid,'revision':0,'start':2,'end':4,'replacement_text':'Friday'})
        assert first.status_code==200,first.text
        first=first.json()
        edit=client.post('/api/replace',json={'session_id':sid,'revision':0,'start':2,'end':4,'mode':'correct','preview_id':first['preview_id']})
        assert edit.status_code==200,edit.text
        revision=edit.json()['revision']
        detected=client.post('/api/transcribe',json={'session_id':sid,'revision':revision,'start':6,'end':8})
        assert detected.status_code==200,detected.text
        spoken=detected.json()['text']
        second=client.post('/api/preview',json={'session_id':sid,'revision':revision,'start':6,'end':8,'replacement_text':spoken,'segment_text':spoken,'mode':'delivery','direction':'naturally excited','language':'original'})
        assert second.status_code==200,second.text
        edit=client.post('/api/replace',json={'session_id':sid,'revision':revision,'start':6,'end':8,'mode':'delivery','preview_id':second.json()['preview_id']})
        assert edit.status_code==200,edit.text
        assert edit.json()['edit_count']==2
        undone=client.post('/api/undo/'+sid,json={'revision':edit.json()['revision']})
        assert undone.status_code==200
        redone=client.post('/api/redo/'+sid,json={'revision':undone.json()['revision']})
        assert redone.status_code==200 and redone.json()['edit_count']==2
        assert client.get('/api/export/'+sid).status_code==200
    assert snapshot(owner_store)==before
    assert owner_store.hget(owner.PREFIX+'budget','used')=='4' # voice + TTS + ASR + TTS; Apply/Undo/Export never charge.


def test_owner_tts_is_not_retried_on_provider_429(owner_store, monkeypatch,tmp_path):
    ref=tmp_path/'ref.wav';ref.write_bytes(wav_bytes(2))
    calls=[]
    async def respond(request): calls.append(request); return httpx.Response(429)
    original=httpx.AsyncClient
    monkeypatch.setattr(httpx,'AsyncClient',lambda *a,**kw:original(transport=httpx.MockTransport(respond),**kw))
    async def invoke():
        marker=usage.context.set('owner')
        try: await fish_audio.generate('Friday',ref,reference_id='mock-private-voice')
        finally:usage.context.reset(marker)
    with pytest.raises(fish_audio.FishError): asyncio.run(invoke())
    assert len(calls)==1
    assert owner_store.hget(owner.PREFIX+'budget','reserved_microusd')==str(owner.estimate('tts', text='Friday', model=fish_audio.correction_model()))

def test_owner_finalization_failure_retains_its_pending_slot(owner_store, monkeypatch):
    original = usage.command
    async def command(*args):
        if len(args) > 1 and args[1] == owner.SETTLE:
            raise HTTPException(503, 'Mock storage failure after the provider response')
        return await original(*args)
    monkeypatch.setattr(usage, 'command', command)
    owner_operation()
    assert owner_store.hget(owner.PREFIX+'budget', 'active') == '1'
    assert owner_store.hget(owner.PREFIX+'budget', 'reserved_microusd') == '200000'
    assert owner_store.scard(owner.PREFIX+'pending') == 1
    with pytest.raises(HTTPException): owner_operation()


def test_owner_and_public_kill_switches_are_independent(owner_store, monkeypatch):
    token = visitor('network')
    asyncio.run(manage('disable'))
    with pytest.raises(HTTPException) as error: owner_operation()
    assert error.value.status_code == 503
    run('reserve', token, 'network')
    monkeypatch.setenv('PUBLIC_AI_ENABLED', 'false')
    assert asyncio.run(manage('enable')) == 'updated'
    owner_operation()
    with pytest.raises(HTTPException): run('reserve', token, 'network')


def test_owner_header_is_allowed_only_for_existing_trusted_cors_origins(owner_store):
    with TestClient(main.app) as client:
        for origin, expected in [('https://tweeq-ruby.vercel.app', 200), ('https://untrusted.example', 400)]:
            response = client.options('/api/owner/status', headers={'Origin':origin,
                'Access-Control-Request-Method':'GET', 'Access-Control-Request-Headers':'authorization,x-owner-mode'})
            assert response.status_code == expected
