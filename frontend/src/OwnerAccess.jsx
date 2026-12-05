import { useEffect, useState } from 'react'
import { authenticateOwner, initializeUsage, setOwnerAccessToken, request } from './api'

export default function OwnerAccess({ usage, disabled, estimateInput }) {
  const [token, setToken] = useState(''), [checking, setChecking] = useState(false), [error, setError] = useState('')
  const owner = usage?.mode === 'owner'
  const [projection, setProjection] = useState(null)
  const estimateKey = JSON.stringify(estimateInput)
  useEffect(() => {
    let active = true
    setProjection(null)
    if (!owner || !estimateInput || disabled) return
    const timer = setTimeout(() => {
      request('/api/owner/estimate', JSON.parse(estimateKey)).then(value => {
        if (active) setProjection(value)
      }).catch(() => { if (active) setProjection(null) })
    }, 350)
    return () => { active = false; clearTimeout(timer) }
  }, [owner, estimateKey, disabled, usage?.spent_microusd])
  const locked = disabled || checking
  async function connect(event) {
    event.preventDefault(); setChecking(true); setError('')
    try { await authenticateOwner(token); setToken('') }
    catch (failure) { setError(failure.message) }
    finally { setChecking(false) }
  }
  function disconnect() {
    setOwnerAccessToken(''); setToken(''); setError('')
    initializeUsage().catch(() => {})
  }
  const dollars = amount => Number.isFinite(amount) ? `$${(amount / 1000000).toFixed(4)}` : 'unavailable'
  return <details className="panel" open><summary>Owner access</summary>
    {owner ? <div>
      <p role="status">{usage.unavailable ? usage.message : `Owner authenticated. Estimated reserved: ${dollars(usage.spent_microusd)} / ${dollars(usage.budget_microusd)}. ${usage.enabled ? 'Owner AI enabled.' : 'Owner AI is disabled.'}`}</p>
      {!usage.unavailable && <dl>
        <dt>Cumulative estimated spending cap</dt><dd>{dollars(usage.budget_microusd)}</dd>
        <dt>Historical reservations</dt><dd>{dollars(usage.historical_microusd)}</dd>
        <dt>Current pending reservations</dt><dd>{dollars(usage.pending_microusd)}</dd>
        <dt>Settled estimated expenditure</dt><dd>{dollars(usage.settled_estimated_microusd)}</dd>
        <dt>Uncertain reservations retained</dt><dd>{dollars(usage.uncertain_microusd)}</dd>
        <dt>Remaining allowance</dt><dd>{dollars(usage.remaining_microusd)}</dd>
        <dt>Projected next preview cost</dt><dd>{projection ? dollars(projection.projected_microusd) : 'Select a region and configure the preview.'}</dd>
      </dl>}
      <p>Estimates include safety margins and voice-preparation policy reserves. They are not verified Fish Audio charges. Speech detection is reserved separately; language selection does not translate text automatically.</p>
      {usage.public_diagnostics && <p>Public restrictions: {usage.public_diagnostics.unavailable ? 'counter inspection unavailable' : usage.public_diagnostics.blockers.join(', ') || 'none detected for this network'}.</p>}
      <button className="secondary" disabled={locked} onClick={disconnect}>Leave owner mode</button>
    </div> : <form onSubmit={connect}>
      <label>Owner access token <input aria-label="Owner access token" type="password" autoComplete="off" spellCheck={false} value={token} disabled={locked} onChange={event => setToken(event.target.value)}/></label>
      <button className="secondary" type="submit" disabled={locked || !token.trim()}>{checking ? 'Verifying owner access...' : 'Verify owner access'}</button>
      <p>The backend verifies this token. It stays in memory until you leave owner mode or reload the page.</p>
    </form>}
    {error && <p role="alert">{error}</p>}
  </details>
}
