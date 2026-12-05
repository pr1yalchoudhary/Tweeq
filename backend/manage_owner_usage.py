"""Private owner ledger management. Never resets counters or calls Fish Audio."""
import argparse
import asyncio
from pathlib import Path
import re
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent / '.env')
from app import owner_access as owner, public_usage as usage

INITIALIZE = """
if redis.call('EXISTS', KEYS[1]) == 1 then return 'already_initialized' end
redis.call('HSET', KEYS[1], 'schema', '2', 'enabled', '0', 'used', 0,
  'reserved_microusd', 0, 'active', 0, 'budget_microusd', ARGV[1], 'concurrency', ARGV[2])
return 'initialized_disabled'
"""
CONFIGURE = """
if redis.call('HGET', KEYS[1], 'schema') ~= '2' or redis.call('HGET', KEYS[1], 'enabled') ~= '0' then return 'disable_budget_first' end
redis.call('HSET', KEYS[1], 'budget_microusd', ARGV[1], 'concurrency', ARGV[2])
return 'limits_updated_counters_preserved'
"""
TOGGLE = """
if redis.call('HGET', KEYS[1], 'schema') ~= '2' then return 'missing_or_invalid_budget' end
redis.call('HSET', KEYS[1], 'enabled', ARGV[1])
return 'updated'
"""


async def manage(action, reservation=None):
    key = owner.PREFIX + 'budget'
    if action in ('initialize', 'configure'):
        cap, concurrency = owner.limits()
        return await usage.command('EVAL', INITIALIZE if action == 'initialize' else CONFIGURE, 1, key, cap, concurrency)
    if action in ('enable', 'disable'):
        if action == 'enable':
            owner.enabled()
            await owner.evaluate('status')  # Fail closed on inconsistent accounting before enabling.
        return await usage.command('EVAL', TOGGLE, 1, key, '1' if action == 'enable' else '0')
    if action == 'resolve':
        if not re.fullmatch('[0-9a-f]{32}', reservation or ''): return 'invalid_reservation'
        if await usage.command('HGET', key, 'enabled') != '0': return 'disable_budget_first'
        return await usage.command('EVAL', usage.FINISH, 3, key, owner.PREFIX + 'reservation:' + reservation,
                                   owner.PREFIX + 'pending', 'operator_resolved_unknown', reservation)
    if action == 'resolve-workflow':
        if not re.fullmatch('[0-9a-f]{32}', reservation or ''): return 'invalid_reservation'
        # Release only unused headroom after inspecting the real service. No refund
        # of any dispatched provider debit; preserve a permanent operator audit.
        return await usage.command('EVAL', """
          if redis.call('HGET', KEYS[1], 'enabled') ~= '0' then return 'disable_budget_first' end
          if redis.call('HGET', KEYS[1], 'active') ~= '0' then return 'resolve_pending_first' end
          local amount = redis.call('HGET', KEYS[2], ARGV[1])
          if not amount then return 'not_found' end
          redis.call('HSET', KEYS[3], ARGV[1], amount)
          redis.call('HDEL', KEYS[2], ARGV[1])
          return 'unused_workflow_hold_released'
        """, 3, key, owner.PREFIX + 'workflow_holds', owner.PREFIX + 'resolved_workflows', reservation)
    return await owner.status()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('initialize', 'configure', 'enable', 'disable', 'inspect', 'resolve', 'resolve-workflow'))
    parser.add_argument('reservation', nargs='?')
    args = parser.parse_args()
    try:
        print(asyncio.run(manage(args.action, args.reservation)))
    except Exception:
        raise SystemExit('Owner usage storage/configuration operation failed. No automatic retry or counter reset.') from None
