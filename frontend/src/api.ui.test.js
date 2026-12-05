import { afterEach, expect, it, vi } from 'vitest'
import { request, downloadAudio } from './api'

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); vi.resetModules(); sessionStorage.clear() })

it('uses an opaque server session and refreshes authoritative usage even after a failed AI call', async () => {
  const api = await import('./api')
  const listener = vi.fn()
  const unsubscribe = api.subscribeUsage(listener)
  const fetch = vi.fn(async (url, options) => {
    if (url.endsWith('/public/session')) return { ok: true, json: async () => ({ mode: 'public', session_token: 'opaque-server-issued-token', remaining: 2 }) }
    expect(options.headers['X-Visitor-Session']).toBe('opaque-server-issued-token')
    if (url.endsWith('/preview')) return { ok: false, status: 429, json: async () => ({ detail: 'Free allowance reached.' }) }
    return { ok: true, json: async () => ({ mode: 'public', remaining: 0, global_remaining: 8 }) }
  })
  vi.stubGlobal('fetch', fetch)
  await Promise.all([api.initializeUsage(), api.initializeUsage()])
  expect(fetch).toHaveBeenCalledTimes(1)
  await expect(api.request('/api/preview', {})).rejects.toThrow('Free allowance reached.')
  await vi.waitFor(() => expect(listener).toHaveBeenLastCalledWith({ mode: 'public', remaining: 0, global_remaining: 8 }))
  expect(fetch.mock.calls.filter(([url]) => url.endsWith('/preview'))).toHaveLength(1)
  expect(fetch.mock.calls.every(([url]) => !url.includes('opaque-server-issued-token'))).toBe(true)
  unsubscribe()
})

it('shows a storage failure without automatically retrying or issuing a generation', async () => {
  const api = await import('./api')
  const listener = vi.fn()
  const unsubscribe = api.subscribeUsage(listener)
  const fetch = vi.fn().mockResolvedValue({ ok: false, status: 503, json: async () => ({ detail: 'Public usage storage is unavailable.' }) })
  vi.stubGlobal('fetch', fetch)
  await expect(api.initializeUsage()).rejects.toThrow('storage is unavailable')
  expect(listener).toHaveBeenCalledWith(expect.objectContaining({ unavailable: true }))
  expect(fetch).toHaveBeenCalledTimes(1)
  unsubscribe()
})

it('routes deployed requests and media URLs without leaking demo codes into URLs or downloads', async () => {
  vi.stubEnv('VITE_API_BASE_URL', 'https://tweeq-backend.onrender.com///')
  vi.resetModules()
  const api = await import('./api')
  api.setDemoAccessToken('private-demo-code')
  const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}), blob: async () => new Blob() })
  vi.stubGlobal('fetch', fetch)
  await api.request('/api/preview', {})
  expect(fetch.mock.calls[0][0]).toBe('https://tweeq-backend.onrender.com/api/preview')
  expect(fetch.mock.calls[0][1].headers.Authorization).toBe('Bearer private-demo-code')
  await api.request('/api/transcribe', {})
  expect(fetch.mock.calls[1][1].headers.Authorization).toBe('Bearer private-demo-code')
  await api.downloadAudio('/api/export/example')
  expect(fetch.mock.calls[2][0]).toBe('https://tweeq-backend.onrender.com/api/export/example')
  expect(fetch.mock.calls[2][1].headers.Authorization).toBeUndefined()
  for (const path of ['/api/audio/example?revision=2', '/api/reference/example', '/api/preview/example', '/api/cleanup/example']) {
    expect(api.apiUrl(path)).toBe('https://tweeq-backend.onrender.com' + path)
  }
  expect(api.apiUrl('blob:local')).toBe('blob:local')
  expect(api.apiUrl('https://example.com/audio.wav')).toBe('https://example.com/audio.wav')
  const open = vi.fn()
  vi.stubGlobal('XMLHttpRequest', class {
    constructor() { this.upload = {} }
    open = open
    send() { this.status = 200; this.responseText = '{}'; this.onload() }
  })
  await api.uploadAudio(new Blob(['audio']), true, vi.fn())
  expect(open).toHaveBeenCalledWith('POST', 'https://tweeq-backend.onrender.com/api/upload')
})

it('times out a stalled generation without retrying or leaving its promise pending', async () => {
  vi.useFakeTimers()
  const fetch = vi.fn((path, options) => new Promise((resolve, reject) => options.signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))))
  vi.stubGlobal('fetch', fetch)
  const pending = expect(request('/api/preview', { replacement_text: 'fixture' })).rejects.toThrow('request timed out')
  await vi.advanceTimersByTimeAsync(150001); await pending
  expect(fetch).toHaveBeenCalledTimes(1)
  expect(vi.getTimerCount()).toBe(0)
})

it('keeps backend errors actionable and clears the timeout after failure', async () => {
  vi.useFakeTimers()
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, json: async () => ({ detail: 'Session expired. Upload again.' }) }))
  await expect(request('/api/replace', {})).rejects.toThrow('Session expired. Upload again.')
  expect(vi.getTimerCount()).toBe(0)
})

it('downloads the existing export endpoint as a blob', async () => {
  const blob = new Blob(['fixture'], { type: 'audio/mpeg' })
  const fetch = vi.fn().mockResolvedValue({ ok: true, blob: async () => blob })
  vi.stubGlobal('fetch', fetch)
  expect(await downloadAudio('/api/export/local-fixture')).toBe(blob)
  expect(fetch.mock.calls[0][0]).toBe('/api/export/local-fixture')
  expect(fetch.mock.calls[0][1].cache).toBe('no-store')
})

it('explains an invalid JSON response instead of exposing parser errors', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => { throw new SyntaxError('Unexpected token') } }))
  await expect(request('/api/preview', {})).rejects.toThrow('backend returned an unreadable response')
})

it('retains safe HTTP and provider diagnostics for the preview failure display', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 502,
    json: async () => ({ detail: 'Fish Audio credits or quota are insufficient.', error_code: 'fish_http_402', upstream_status: 402 }) }))
  await expect(request('/api/preview', {})).rejects.toMatchObject({ status: 502, code: 'fish_http_402', upstreamStatus: 402 })
})
it('keeps owner credentials in memory and validates against the backend before owner status', async () => {
  const api = await import('./api')
  const listener = vi.fn(); const unsubscribe = api.subscribeUsage(listener)
  const token = 'owner-test-runtime-token-' + 'x'.repeat(43)
  const ownerStatus = { mode: 'owner', enabled: true, budget_microusd: 1000000, spent_microusd: 0 }
  const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => ownerStatus })
  vi.stubGlobal('fetch', fetch)
  expect(await api.authenticateOwner(token)).toEqual(ownerStatus)
  expect(listener).toHaveBeenLastCalledWith(ownerStatus)
  for (const path of ['/api/preview', '/api/transcribe', '/api/public/usage']) await api.request(path, path.endsWith('usage') ? undefined : {})
  for (const [url, options] of fetch.mock.calls) {
    expect(options.headers.Authorization).toBe('Bearer ' + token)
    expect(options.headers['X-Owner-Mode']).toBe('true')
    expect(url.includes(token)).toBe(false)
    expect(JSON.stringify(options.body || '').includes(token)).toBe(false)
  }
  expect(JSON.stringify(sessionStorage).includes(token)).toBe(false)
  expect((JSON.stringify(window.localStorage) || '').includes(token)).toBe(false)
  expect(api.apiUrl('/api/audio/example')).not.toContain(token)
  api.setOwnerAccessToken('')
  await api.request('/api/public/session', {})
  expect(fetch.mock.calls.at(-1)[1].headers['X-Owner-Mode']).toBeUndefined()
  expect(fetch.mock.calls.at(-1)[1].headers.Authorization).toBeUndefined()
  unsubscribe()
})

it('does not let a stale public initialization replace authenticated owner state', async () => {
  const api = await import('./api'), listener = vi.fn()
  const unsubscribe = api.subscribeUsage(listener)
  let finishPublic
  const ownerStatus = { mode: 'owner', enabled: true }
  vi.stubGlobal('fetch', vi.fn(async url => url.endsWith('/owner/status')
    ? { ok: true, json: async () => ownerStatus }
    : new Promise(resolve => { finishPublic = resolve })))
  const pending = api.initializeUsage()
  await api.authenticateOwner('owner-runtime-test-' + 'x'.repeat(43))
  finishPublic({ ok: true, json: async () => ({ mode: 'public', session_token: 'stale-public-token' }) })
  await pending
  expect(listener).toHaveBeenLastCalledWith(ownerStatus)
  expect(sessionStorage.getItem('tweeq-anonymous-session')).toBeNull()
  unsubscribe()
})

it('clears a rejected owner credential and does not retry generation', async () => {
  const api = await import('./api')
  const fetch = vi.fn().mockResolvedValueOnce({ ok: false, status: 401, json: async () => ({ detail: 'Owner authentication failed.' }) })
    .mockResolvedValue({ ok: true, json: async () => ({ mode: 'public' }) })
  vi.stubGlobal('fetch', fetch)
  await expect(api.authenticateOwner('wrong-runtime-token')).rejects.toThrow('Owner authentication failed')
  await api.request('/api/public/session', {})
  expect(fetch.mock.calls.at(-1)[1].headers.Authorization).toBeUndefined()
  expect(fetch.mock.calls.filter(([url]) => url.endsWith('/preview'))).toHaveLength(0)
})
