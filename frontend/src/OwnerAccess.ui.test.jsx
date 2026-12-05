import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import OwnerAccess from './OwnerAccess'
import { request } from './api'
vi.mock('./api', () => ({ request: vi.fn(), authenticateOwner: vi.fn(), initializeUsage: vi.fn(), setOwnerAccessToken: vi.fn() }))
globalThis.IS_REACT_ACT_ENVIRONMENT = true
let root, container
afterEach(async () => { if (root) await act(async () => root.unmount()); container?.remove(); vi.useRealTimers() })
it('shows historical, held, settled estimates and a read-only projected quote privately', async () => {
  vi.useFakeTimers()
  request.mockResolvedValue({ projected_microusd: 1125 })
  container = document.createElement('div'); document.body.append(container); root = createRoot(container)
  const usage = { mode: 'owner', enabled: true, budget_microusd: 2000000, historical_microusd: 1000000,
    pending_microusd: 1000, settled_estimated_microusd: 2500, uncertain_microusd: 500,
    spent_microusd: 1004000, remaining_microusd: 996000 }
  const body = { session_id: 'fixture', revision: 1, start: 2, end: 4, replacement_text: 'Friday' }
  await act(async () => root.render(<OwnerAccess usage={usage} estimateInput={body}/>))
  await act(async () => vi.advanceTimersByTimeAsync(351))
  expect(request).toHaveBeenCalledWith('/api/owner/estimate', body)
  for (const value of ['$2.0000', '$1.0000', '$0.0010', '$0.0025', '$0.0005', '$0.9960', '$0.0011']) expect(container.textContent).toContain(value)
  expect(container.textContent).toContain('not verified Fish Audio charges')
  expect(request.mock.calls.some(([path]) => ['/api/preview','/api/transcribe'].includes(path))).toBe(false)
})
it('does not fetch a quote or show private ledger fields before owner authentication', async () => {
  request.mockClear(); vi.useFakeTimers()
  container = document.createElement('div'); document.body.append(container); root = createRoot(container)
  await act(async () => root.render(<OwnerAccess usage={{ mode: 'public' }} estimateInput={{ replacement_text: 'Friday' }}/>))
  await act(async () => vi.advanceTimersByTimeAsync(500))
  expect(request).not.toHaveBeenCalled()
  expect(container.textContent).not.toContain('Historical reservations')
})
