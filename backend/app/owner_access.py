"""Server-authenticated owner access with a separate, durable estimated-spend ledger."""
import hashlib
import hmac
import os
import re
import secrets
import json
import time
from contextvars import ContextVar
from contextlib import asynccontextmanager
from .owner_costs import estimate, PRICING_VERSION

from fastapi import HTTPException
from . import public_usage as usage

PREFIX = 'tweeq:{owner-v1}:'  # Never rotate this namespace to replenish spending.
request_nonce = ContextVar('owner_request_nonce', default='')
workflow_id = ContextVar('owner_workflow_id', default='')
reuse_scope = ContextVar('owner_reuse_scope', default='')

RESERVE = r'''
local function count(field)
  local raw = redis.call('HGET', KEYS[1], field)
  if not raw or not string.match(raw, '^%d+$') then return nil end
  local n = tonumber(raw)
  if n > 1000000000000 then return nil end
  return n
end
local used, spent, active, cap, concurrency = count('used'), count('reserved_microusd'), count('active'), count('budget_microusd'), count('concurrency')
if redis.call('HGET', KEYS[1], 'schema') ~= '2' or not used or not spent or not active or not cap
  or not concurrency or concurrency < 1 or active > used then return {'storage'} end
local debits = redis.call('HVALS', KEYS[3])
local total = 0
for _, debit in ipairs(debits) do
  if not string.match(debit, '^%d+$') then return {'storage'} end
  total = total + tonumber(debit)
end
if #debits ~= used or total ~= spent or redis.call('SCARD', KEYS[4]) ~= active then return {'storage'} end
local released = 0
local credits = redis.call('HGETALL', KEYS[5])
for i = 1, #credits, 2 do
  local debit = redis.call('HGET', KEYS[3], credits[i])
  if not debit or not string.match(credits[i+1], '^%d+$') or tonumber(credits[i+1]) > tonumber(debit) then return {'storage'} end
  if redis.call('HGET', ARGV[12] .. 'reservation:' .. credits[i], 'state') ~= 'released_unbilled' then return {'storage'} end
  released = released + tonumber(credits[i+1])
end
local held = 0
for _, amount in ipairs(redis.call('HVALS', KEYS[7])) do
  if not string.match(amount, '^%d+$') then return {'storage'} end
  held = held + tonumber(amount)
end
cap = math.min(cap, tonumber(ARGV[3]))
concurrency = math.min(concurrency, tonumber(ARGV[4]))
if ARGV[1] == 'status' then
  return {'ok', spent - released + held, cap, used, active, redis.call('HGET', KEYS[1], 'enabled') == '1' and 1 or 0}
end
if redis.call('HGET', KEYS[1], 'enabled') ~= '1' then return {'disabled'} end
local cost = tonumber(ARGV[2])
if not cost or cost < 1 or cost > 1000000000000 then return {'storage'} end
if ARGV[1] == 'preflight' then
  if spent - released + held + cost > cap then return {'budget'} end
  if active + redis.call('HLEN', KEYS[7]) >= concurrency then return {'busy'} end
  redis.call('HSET', KEYS[7], ARGV[5], cost)
  return {'ok', spent - released + held + cost, cap, used, active, 1}
end
local allowance = 0
if ARGV[9] ~= '' then
  allowance = tonumber(redis.call('HGET', KEYS[7], ARGV[9]) or '-1')
  if allowance < cost then return {'budget'} end
elseif redis.call('HLEN', KEYS[7]) > 0 then return {'busy'} end
local previous = redis.call('HGET', KEYS[6], ARGV[7])
if previous then
  local previous_state = redis.call('HGET', ARGV[12] .. 'reservation:' .. previous, 'state')
  if ARGV[6] == 'tts' or previous_state ~= 'settled_estimate' or redis.call('EXISTS', KEYS[8]) == 1 then return {'duplicate'} end
end
if spent - released + held + cost - (allowance > 0 and cost or 0) > cap then return {'budget'} end
if active >= concurrency then return {'busy'} end
if redis.call('EXISTS', KEYS[2]) == 1 then return {'duplicate'} end
redis.call('HSET', KEYS[3], ARGV[5], cost)
redis.call('SADD', KEYS[4], ARGV[5])
redis.call('HINCRBY', KEYS[1], 'used', 1)
redis.call('HINCRBY', KEYS[1], 'reserved_microusd', cost)
redis.call('HINCRBY', KEYS[1], 'active', 1)
redis.call('HSET', KEYS[2], 'state', 'pending', 'kind', ARGV[6], 'reserved_microusd', cost)
redis.call('HSET', KEYS[2], 'metadata', ARGV[8], 'fingerprint', ARGV[7], 'created_at', ARGV[10], 'updated_at', ARGV[10], 'pricing_version', ARGV[11])
redis.call('HSET', KEYS[6], ARGV[7], ARGV[5])
if allowance > 0 then redis.call('HINCRBY', KEYS[7], ARGV[9], -cost) end
return {'ok', spent + cost, cap, used + 1, active + 1, 1}
'''

SETTLE = r'''
if redis.call('SISMEMBER', KEYS[3], ARGV[1]) == 0 then
  if redis.call('HGET', KEYS[2], 'state') == ARGV[2] then return 'finished' end
  return 'already_finished'
end
local cost = redis.call('HGET', KEYS[2], 'reserved_microusd')
if not cost or redis.call('HGET', KEYS[1], 'active') == '0' then return 'invalid' end
redis.call('HSET', KEYS[2], 'state', ARGV[2], 'updated_at', ARGV[3], 'provider_outcome', ARGV[4], 'http_status', ARGV[5])
if ARGV[2] == 'released_unbilled' then
  redis.call('HSET', KEYS[4], ARGV[1], cost)
  redis.call('HDEL', KEYS[5], redis.call('HGET', KEYS[2], 'fingerprint'))
end
redis.call('HINCRBY', KEYS[1], 'active', -1)
redis.call('SREM', KEYS[3], ARGV[1])
return 'finished'
'''

SUMMARY = r'''
local historical, pending, settled, uncertain, released = 0, 0, 0, 0, 0
local ledger = redis.call('HGETALL', KEYS[1])
for i = 1, #ledger, 2 do
  local state = redis.call('HGET', ARGV[1] .. 'reservation:' .. ledger[i], 'state')
  local amount = tonumber(ledger[i+1])
  if state == 'completed' or (state == 'operator_resolved_unknown' and redis.call('HEXISTS', ARGV[1] .. 'reservation:' .. ledger[i], 'metadata') == 0) then historical = historical + amount
  elseif state == 'settled_estimate' then settled = settled + amount
  elseif state == 'released_unbilled' then released = released + amount
  elseif state == 'pending' then pending = pending + amount
  else uncertain = uncertain + amount end
end
for _, value in ipairs(redis.call('HVALS', KEYS[2])) do pending = pending + tonumber(value) end
return {historical, pending, settled, uncertain, released}
'''


def fingerprint(*parts):
    # Scope private reuse to the owner verifier AND provider account, not public sessions.
    scope = os.getenv('OWNER_ACCESS_TOKEN_SHA256', '') + ':' + os.getenv('FISH_AUDIO_API_KEY', '')
    return hmac.new(scope.encode(), json.dumps(parts, sort_keys=True, default=str).encode(), hashlib.sha256).hexdigest()


async def cached(key):
    raw = await usage.command('GET', PREFIX + 'cache:' + key)
    return json.loads(raw) if raw else None


async def cache(key, value, ttl=604800):
    await usage.command('SET', PREFIX + 'cache:' + key, json.dumps(value), *(('EX', ttl) if ttl else ()))


class Receipt:
    def __init__(self, value=None):
        self.cached = value
        self.result = None
        self.provider_status = None


@asynccontextmanager
async def operation(kind, **details):
    fp = details.get('fingerprint')
    value = await cached(fp) if fp and kind in ('voice_create', 'voice_status', 'asr') else None
    receipt = Receipt(value)
    if value is not None:
        yield receipt
        return
    rid = await reserve_operation(kind, **details)
    state = 'uncertain'
    try:
        yield receipt
        state = 'settled_estimate'
        if fp and receipt.result is not None and kind in ('voice_create', 'voice_status', 'asr'):
            await cache(fp, receipt.result, None if kind == 'voice_create' else 30 if kind == 'voice_status' else 604800)
    except Exception as exc:
        # File ASR errors are explicitly unbilled. Do not refund ambiguous timeouts,
        # interrupted streams, invalid successful responses, or undocumented TTS failures.
        import httpx
        state = 'uncertain'
        code = getattr(exc, 'upstream_status', None)
        if isinstance(exc, httpx.ConnectError) or (kind == 'asr' and code is not None and code != 200):
            state = 'released_unbilled'
        raise
    finally:
        try:
            await finish_operation(rid, state, provider_status=receipt.provider_status)
        except Exception:
            # Durable pending debit/slot survives; never retry a provider on storage failure.
            import logging
            logging.getLogger('uvicorn.error').warning('Owner settlement unavailable; allowance retained.')


def requested(request):
    return 'x-owner-mode' in request.headers


def authenticate(request):
    """An intent flag is never authorization. Only a high-entropy runtime bearer works."""
    expected = os.getenv('OWNER_ACCESS_TOKEN_SHA256', '').strip().lower()
    if not re.fullmatch(r'[0-9a-f]{64}', expected):
        raise HTTPException(503, 'Owner access is not configured on this backend.')
    headers = request.headers.getlist('authorization')
    scheme, _, token = (headers[0] if len(headers) == 1 else '').partition(' ')
    supplied = hashlib.sha256(token.encode()).hexdigest()
    if (request.headers.getlist('x-owner-mode') != ['true'] or scheme.lower() != 'bearer'
            or not re.fullmatch(r'[A-Za-z0-9_-]{43,128}', token)
            or not hmac.compare_digest(supplied, expected)):
        raise HTTPException(401, 'Owner authentication failed. Enter a valid owner access token.',
                            headers={'WWW-Authenticate': 'Bearer'})


def enabled():
    if os.getenv('OWNER_AI_ENABLED', 'false').lower() != 'true':
        raise HTTPException(503, 'Owner AI generation is disabled.')
    if os.getenv('OWNER_COST_REVIEWED', 'false').lower() != 'true':
        raise HTTPException(503, 'Owner cost estimates must be reviewed before enabling AI.')


def limits():
    return usage.dollars('OWNER_BUDGET_USD', '1'), usage.positive_int('OWNER_AI_CONCURRENCY', 1, 10)


async def evaluate(action, *, cost=1, kind='status', rid='status', fp='', metadata=None):
    cap, concurrency = limits()
    keys = [PREFIX + 'budget', PREFIX + 'reservation:' + rid, PREFIX + 'ledger', PREFIX + 'pending',
            PREFIX + 'releases', PREFIX + 'fingerprints', PREFIX + 'workflow_holds', PREFIX + 'cache:' + (fp or rid)]
    result = await usage.command('EVAL', RESERVE, len(keys), *keys, action, cost, cap, concurrency, rid, kind,
                                 fp or rid, json.dumps(metadata or {}), workflow_id.get(), str(time.time()), PRICING_VERSION, PREFIX)
    errors = {
        'storage': (503, 'Owner budget storage is unavailable or uninitialized. No AI request was sent.'),
        'disabled': (503, 'Owner AI generation is disabled in the spending ledger.'),
        'budget': (429, 'Owner estimated spending cap reached. Review usage before raising the cap.'),
        'busy': (429, 'An owner AI request is still active. Wait or inspect pending reservations.'),
        'duplicate': (409, 'This owner AI operation is already reserved.'),
    }
    if not isinstance(result, list) or not result or result[0] != 'ok':
        code = result[0] if isinstance(result, list) and result else 'storage'
        status, message = errors.get(code, errors['storage'])
        raise HTTPException(status, message, headers={'X-Tweeq-Usage-Restriction': 'owner_' + str(code)})
    if len(result) != 6 or any(type(n) is not int or not 0 <= n <= 1000000000000 for n in result[1:]):
        raise HTTPException(503, 'Owner budget storage returned an invalid result.')
    return result


async def reserve_operation(kind, **details):
    enabled()
    cost = estimate(kind, **details)
    rid = secrets.token_hex(16)
    metadata = {key: details[key] for key in ('model', 'seconds', 'audio_bytes', 'payload_bytes', 'scope') if key in details}
    metadata['input_bytes'] = len(details.get('text', '').encode('utf-8'))
    metadata['estimated_microusd'] = cost
    await evaluate('reserve', cost=cost, kind=kind, rid=rid, fp=details.get('fingerprint', ''), metadata=metadata)
    return rid


async def finish_operation(rid, outcome, *, provider_status=None):
    state = {'completed': 'settled_estimate', 'interrupted': 'uncertain', 'failed_or_unknown': 'uncertain'}.get(outcome, outcome)
    result = await usage.command('EVAL', SETTLE, 5, PREFIX + 'budget', PREFIX + 'reservation:' + rid,
                                 PREFIX + 'pending', PREFIX + 'releases', PREFIX + 'fingerprints',
                                 rid, state, str(time.time()), 'response_validated' if state == 'settled_estimate' else outcome,
                                 str(provider_status or ''))
    if result != 'finished':
        raise HTTPException(503, 'Owner reservation finalization unavailable; debit and pending slot retained.')


@asynccontextmanager
async def workflow(cost):
    """Atomically hold a complete preview's allowance before its first provider call.

    A process crash retains the hold, failing closed until an operator reviews it.
    Child debits consume the hold; finally releases only UNUSED workflow headroom.
    """
    if usage.context.get() != 'owner':
        yield
        return
    enabled()
    rid = secrets.token_hex(16)
    await evaluate('preflight', cost=cost, rid=rid)
    marker = workflow_id.set(rid)
    try:
        yield
    finally:
        workflow_id.reset(marker)
        await usage.command('HDEL', PREFIX + 'workflow_holds', rid)


async def status():
    result = await evaluate('status')
    historical, pending, settled, uncertain, released = await usage.command('EVAL', SUMMARY, 2,
                                                                          PREFIX + 'ledger', PREFIX + 'workflow_holds', PREFIX)
    return {'mode': 'owner', 'spent_microusd': result[1], 'budget_microusd': result[2],
            'historical_microusd': historical, 'pending_microusd': pending,
            'settled_estimated_microusd': settled, 'uncertain_microusd': uncertain,
            'released_unbilled_microusd': released,
            'remaining_microusd': max(0, result[2] - result[1]), 'actual_charges_microusd': None,
            'pricing_version': PRICING_VERSION,
            'operations': result[3], 'active': result[4],
            'enabled': bool(result[5] and os.getenv('OWNER_AI_ENABLED', 'false').lower() == 'true'
                            and os.getenv('OWNER_COST_REVIEWED', 'false').lower() == 'true'),
            'message': 'Owner access uses a separate estimated spending cap. Public allowances are unchanged.'}


async def public_diagnostics(request):
    """Read-only, authenticated diagnostic of the calling browser's public restrictions."""
    try:
        raw = await usage.command('HGETALL', usage.PREFIX + 'budget')
        budget = raw if isinstance(raw, dict) else dict(zip(raw[::2], raw[1::2]))
        g, v, i, concurrency, cap = usage.limits()
        fields = ('used', 'reserved_microusd', 'active', 'global_limit', 'visitor_limit', 'ip_limit', 'concurrency', 'budget_microusd')
        values = {field: int(budget[field]) for field in fields}
        ip = usage.ip_key(request)
        network = int(await usage.command('HGET', usage.PREFIX + 'ip:' + ip, 'used') or 0)
        visitor = None
        token = request.headers.get('x-visitor-session', '')
        if token:
            key = usage.PREFIX + 'visitor:' + usage.token_key(token)
            if await usage.command('HGET', key, 'ip') == ip:
                visitor = int(await usage.command('HGET', key, 'used') or 0)
        rate = int(await usage.command('GET', usage.PREFIX + 'rate:' + ip) or 0)
        blockers = []
        if budget.get('enabled') != '1': blockers.append('public_ledger_disabled')
        if os.getenv('PUBLIC_AI_ENABLED', os.getenv('PUBLIC_GENERATIONS_ENABLED', 'false')).lower() != 'true' or os.getenv('PUBLIC_GENERATIONS_ENABLED', 'true').lower() != 'true': blockers.append('public_environment_disabled')
        if values['used'] >= min(g, values['global_limit']): blockers.append('global_operations')
        if values['reserved_microusd'] + usage.dollars('PUBLIC_OPERATION_RESERVE_USD', '0.20') > min(cap, values['budget_microusd']): blockers.append('global_estimated_budget')
        if visitor is not None and visitor >= min(v, values['visitor_limit']): blockers.append('visitor_operations')
        if network >= min(i, values['ip_limit']): blockers.append('network_operations')
        if values['active'] >= min(concurrency, values['concurrency']): blockers.append('concurrency')
        if rate >= 2: blockers.append('network_rate')
        return {'public_budget': values, 'network_used': network, 'visitor_used': visitor,
                'blockers': blockers, 'note': 'Read-only; no public counters changed. Cost-specific reservations can require more headroom.'}
    except (HTTPException, KeyError, TypeError, ValueError):
        return {'unavailable': True, 'note': 'Public counters could not be inspected; no counters were changed.'}
