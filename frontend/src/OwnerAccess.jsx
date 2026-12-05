import { useState } from 'react'
import { authenticateOwner, initializeUsage, setOwnerAccessToken } from './api'

export default function OwnerAccess({ usage, disabled }) {
  const [token, setToken] = useState(''), [checking, setChecking] = useState(false), [error, setError] = useState('')
  const owner = usage?.mode === 'owner'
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
  const dollars = amount => Number.isFinite(amount) ? `$${(amount / 1000000).toFixed(2)}` : 'unavailable'
  return <details className="panel" open><summary>Owner access</summary>
    {owner ? <div>
      <p role="status">{usage.unavailable ? usage.message : `Owner authenticated. Estimated reserved: ${dollars(usage.spent_microusd)} / ${dollars(usage.budget_microusd)}. ${usage.enabled ? 'Owner AI enabled.' : 'Owner AI is disabled.'}`}</p>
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
