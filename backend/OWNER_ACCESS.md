# Owner-access production operations

The existing production service loads owner settings from Render environment
variables. The persistent owner ledger is separate from public demo accounting.
Its approved cumulative estimated spending cap is $2, with one concurrent owner
workflow. The original $1/five-operation history remains unchanged. This is $1
additional allowance, not a fresh $2 budget.

## Pricing and settlement (reviewed December 5, 2026)

Owner estimation is independent of public floors. All amounts use integer microUSD:

- S2.1 Pro / S2 Pro: `ceil(UTF8_bytes * 15 * 1.25)`.
- Drama 3: `ceil(UTF8_bytes * 50 * 1.25)`.
- Transcribe 1 Pro: `ceil(actual_seconds) * 125`.
- Include complete rendered directions/tags and inline reference text when sent.
- No promotional discounts. The explicit 25% margin is retained as settled
  estimated expenditure; it is never presented as verified provider billing.
- Voice creation has no published standalone rate: retain a $0.20 policy reserve.
  A status lookup has a $0.001 policy reserve. Neither is assumed free. Owner voice
  setup performs at most one status lookup per preview and caches it for 30 seconds.
- The retired free correction-model identifier is no longer sent. Use the officially
  supported paid counterpart `FISH_AUDIO_MODEL=s2.1-pro`; no automatic fallback.

Sources: [pricing](https://docs.fish.audio/developer-guide/models-pricing/pricing-and-rate-limits)
and [current official REST reference](https://github.com/fishaudio/docs/blob/main/.mintlify/skills/fish-audio-api/SKILL.md).

The original `ledger` and gross `reserved_microusd` remain append-only. A separate
`releases` hash records confirmed-unbilled credits. Net allowance consumption is
gross debits minus releases plus unused workflow holds. Lua validates the original
ledger totals, credits and pending cardinality and atomically reserves/settles.
Legacy records remain `completed` (historical, actual billing unknown). New records
transition from `pending` to `settled_estimate`, `released_unbilled`, or `uncertain`.
Metadata stores timestamps, kind, model, byte count/duration, hashed request scope,
fingerprint, pricing version and HTTP outcome. No raw speech/text enters audit
metadata. Actual provider charges are explicitly unknown, never fabricated.

Confirmed ASR HTTP errors are released according to documented file-ASR billing.
Connection-establishment failures are released; response timeouts, disconnects,
invalid successful responses, cancellations and undocumented TTS errors retain
their estimate. No automatic provider retries. Settlement-storage failures retain
the pending debit/slot. No historical reservations are automatically refunded.

Preview preflight atomically holds voice setup/status plus the full generation
estimate before sending anything. Child operations consume the hold; only unused
headroom is released at the end. Speech detection is a separate action before the
user configures a performance; it reserves its exact extracted duration.

Atomic fingerprints prevent duplicate provider submissions. Preview request UUIDs
reuse a completed session preview on transport retry; an explicit Generate click
creates a fresh UUID for intentional regeneration. After a crash, a completed TTS
fingerprint without a local preview returns a conflict, never silently rebills.
Voice identifiers persist without expiry; transcripts are cached for seven days in private owner Redis keys,
scoped by owner verifier/provider account and reference/recording content. Transcript
scope also includes recording revision and exact selection. Changes invalidate keys.
Re-uploading an identical original can reuse its voice across backend restarts; this
does not turn ephemeral editing sessions into durable storage or persist audio in Redis.

A crash can retain an unused workflow hold. Inspect `workflow_holds` and reservations
while owner access is disabled; never delete pending provider debits or refund uncertain
charges to unlock it. `resolve-workflow <id>` releases only unused workflow headroom,
requires the ledger disabled and zero active operations, and records an audit event.
Resolve pending operations with the existing conservative operator procedure first.

Language selection is a normalization hint, not automatic translation. The existing
translated-text field supplies target-language words; Drama 3 synthesizes that script.
No new translation provider or paid translation request is introduced.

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
