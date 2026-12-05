"""Server-authenticated owner access with a separate, durable estimated-spend ledger."""
import hashlib
import hmac
import os
import re
import secrets

from fastapi import HTTPException
from . import public_usage as usage

PREFIX = 'tweeq:{owner-v1}:'  # Never rotate this namespace to replenish spending.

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
cap = math.min(cap, tonumber(ARGV[3]))
concurrency = math.min(concurrency, tonumber(ARGV[4]))
if ARGV[1] == 'status' then
  return {'ok', spent, cap, used, active, redis.call('HGET', KEYS[1], 'enabled') == '1' and 1 or 0}
end
if redis.call('HGET', KEYS[1], 'enabled') ~= '1' then return {'disabled'} end
local cost = tonumber(ARGV[2])
if not cost or cost < 1 or cost > 1000000000000 then return {'storage'} end
if spent + cost > cap then return {'budget'} end
if active >= concurrency then return {'busy'} end
if redis.call('EXISTS', KEYS[2]) == 1 then return {'duplicate'} end
redis.call('HSET', KEYS[3], ARGV[5], cost)
redis.call('SADD', KEYS[4], ARGV[5])
redis.call('HINCRBY', KEYS[1], 'used', 1)
redis.call('HINCRBY', KEYS[1], 'reserved_microusd', cost)
redis.call('HINCRBY', KEYS[1], 'active', 1)
redis.call('HSET', KEYS[2], 'state', 'pending', 'kind', ARGV[6], 'reserved_microusd', cost)
return {'ok', spent + cost, cap, used + 1, active + 1, 1}
'''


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


async def evaluate(action, *, cost=1, kind='status', rid='status'):
    cap, concurrency = limits()
    keys = [PREFIX + 'budget', PREFIX + 'reservation:' + rid, PREFIX + 'ledger', PREFIX + 'pending']
    result = await usage.command('EVAL', RESERVE, len(keys), *keys, action, cost, cap, concurrency, rid, kind)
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
    # Retain the public estimator's conservative floors; owner overrides may tighten it.
    cost = max(usage.estimate(kind, **details), usage.dollars('OWNER_OPERATION_RESERVE_USD', '0.20'))
    rid = secrets.token_hex(16)
    await evaluate('reserve', cost=cost, kind=kind, rid=rid)
    return rid


async def finish_operation(rid, outcome):
    result = await usage.command('EVAL', usage.FINISH, 3, PREFIX + 'budget', PREFIX + 'reservation:' + rid,
                                 PREFIX + 'pending', outcome, rid)
    if result != 'finished':
        raise HTTPException(503, 'Owner reservation finalization unavailable; debit and pending slot retained.')


async def status():
    result = await evaluate('status')
    return {'mode': 'owner', 'spent_microusd': result[1], 'budget_microusd': result[2],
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
