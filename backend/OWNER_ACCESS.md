# Owner-access production operations

The existing production service loads owner settings from Render environment
variables. The persistent owner ledger is separate from public demo accounting.
Its approved estimated spending cap is $1, with one concurrent owner operation
and at least $0.20 reserved per provider attempt.

## Access and non-billable checks

1. Open `https://tweeq-ruby.vercel.app/?owner=1`.
2. Enter the private owner token at runtime and select **Verify owner access**.
3. Confirm **Owner authenticated**, **Owner AI enabled**, and the displayed cap.
4. Collapse the Owner access panel if desired. Do not reload during an editing
   session: the runtime token deliberately clears on reload.

Authentication/status requests only inspect Redis. They do not call Fish Audio.
The authenticated `/api/owner/status` response reports the owner cap/spending and
public quota diagnostics. Missing or invalid owner credentials must be rejected.

Generation and automatic selected-segment transcription are billable operations.
Do not trigger either merely to check deployment readiness. Local tests use
mocked providers and synthetic audio to verify the editing workflow.

## Preserve accounting and secrets

- Keep public limits and `tweeq:{public-v1}:*` keys unchanged.
- Owner keys use `tweeq:{owner-v1}:*`; never rotate the namespace or clear keys to
  replenish an allowance. Raising an environment cap alone cannot expand the
  persisted cap.
- Store only the token's SHA-256 verifier on Render. Never commit the token,
  verifier, Fish Audio key or datastore credentials, or put them in Vercel's
  frontend environment variables.
- Use `OWNER_AI_ENABLED=false` for an owner emergency stop. The private ledger
  disable command provides the independent datastore shutdown control.
- The normal Start Command stays
  `uvicorn app.main:app --host 0.0.0.0 --port $PORT --no-proxy-headers`.
  Initialization/enabling commands must not remain in the Start Command.

The root README documents private ledger initialization, cap changes and pending
operation reconciliation. All such commands preserve spending already recorded.
