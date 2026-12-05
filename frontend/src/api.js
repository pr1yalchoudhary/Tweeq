const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || '').trim().replace(/\/+$/, '')
let demoAccessToken = ''
let ownerAccessToken = ''
let authRevision = 0
let visitorSession = ''
let usageListener = () => {}
let usageSubscribed = false
let initialization

export function setDemoAccessToken(value) { demoAccessToken = value.trim() }

export function setOwnerAccessToken(value) {
  ownerAccessToken = value.trim()
  authRevision++
  initialization = undefined
}

export async function authenticateOwner(value) {
  setOwnerAccessToken(value)
  const revision = authRevision
  try {
    const status = await request('/api/owner/status')
    if (status.mode !== 'owner') throw new Error('Owner verification returned an invalid response.')
    if (revision === authRevision) usageListener(status)
    return status
  } catch (error) {
    if (revision === authRevision) setOwnerAccessToken('')
    throw error
  }
}


export function subscribeUsage(listener) {
  usageListener = listener
  usageSubscribed = true
  return () => { if (usageListener === listener) { usageListener = () => {}; usageSubscribed = false } }
}

function rememberSession(token) {
  visitorSession = token || ''
  // Opaque server-issued credential only; Redis remains the quota authority.
  try { sessionStorage.setItem('tweeq-anonymous-session', visitorSession) } catch { /* memory fallback */ }
}

export async function refreshUsage() {
  const revision = authRevision
  try {
    const status = await request(ownerAccessToken ? '/api/owner/status' : '/api/public/usage')
    if (revision === authRevision) usageListener(status)
    return status
  } catch (error) {
    if (revision === authRevision) usageListener({ mode: ownerAccessToken ? 'owner' : 'public', unavailable: true, message: error.message })
    throw error
  }
}

export function initializeUsage() {
  if (initialization) return initialization
  const revision = authRevision
  initialization = (async () => {
    try { visitorSession = sessionStorage.getItem('tweeq-anonymous-session') || '' } catch { /* memory fallback */ }
    try {
      if (ownerAccessToken) return await refreshUsage()
      if (visitorSession) {
        try { return await refreshUsage() } catch (error) { if (error.status !== 401) throw error }
      }
      const status = await request('/api/public/session', {})
      if (revision === authRevision) { rememberSession(status.session_token); usageListener(status) }
      return status
    } catch (error) {
      if (revision === authRevision) usageListener({ mode: ownerAccessToken ? 'owner' : 'public', unavailable: true, message: error.message })
      throw error
    }
  })().finally(() => { if (revision === authRevision) initialization = undefined })
  return initialization
}

export function apiUrl(path) {
  if (!path || /^(https?:|blob:|data:)/i.test(path)) return path
  return `${API_BASE_URL}${path.startsWith('/') ? path : '/' + path}`
}

async function perform(path, body, kind, timeoutMs) {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    let response
    try {
      const headers = body ? { 'Content-Type': 'application/json' } : {}
      if (visitorSession) headers['X-Visitor-Session'] = visitorSession
      if (ownerAccessToken && path.startsWith('/api/')) {
        headers.Authorization = `Bearer ${ownerAccessToken}`
        headers['X-Owner-Mode'] = 'true'
      } else if (demoAccessToken && ['/api/preview', '/api/transcribe'].includes(path)) headers.Authorization = `Bearer ${demoAccessToken}`
      response = await fetch(apiUrl(path), { signal: controller.signal, headers,
        ...(kind === 'blob' ? { cache: 'no-store' } : {}),
        ...(body ? { method: 'POST', body: JSON.stringify(body) } : {}) })
    } catch (error) {
      if (error.name === 'AbortError') throw error
      throw new Error('Cannot reach the backend. Check the server and API URL configuration, then try again.')
    }
    if (!response.ok) {
      const data = await response.json().catch(() => ({}))
      const error = new Error(typeof data.detail === 'string' ? data.detail : 'The request failed. Please try again.')
      error.status = response.status
      error.code = data.error_code
      error.upstreamStatus = data.upstream_status
      throw error
    }
    return await (kind === 'blob' ? response.blob() : response.json())
  } catch (error) {
    if (error.name === 'AbortError' || controller.signal.aborted) throw new Error('The request timed out. Your text is saved. Check the backend before trying again.' + (path === '/api/preview' ? ' Generation may already have consumed credits.' : ''))
    if (error instanceof SyntaxError) throw new Error('The backend returned an unreadable response. Check the server, then try again. Your text is saved.')
    throw error
  } finally {
    clearTimeout(timer)
    if (usageSubscribed && ['/api/preview', '/api/transcribe'].includes(path)) {
      // Errors and partial multi-call previews can consume quota too. Never retry AI.
      refreshUsage().catch(() => {})
    }
  }
}

export const request = (path, body) => perform(path, body, 'json', 150000)
export const downloadAudio = path => perform(path, undefined, 'blob', 90000)

export function uploadAudio(file, consent, progress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', apiUrl('/api/upload'))
    xhr.timeout = 150000
    xhr.upload.onprogress = event => { if (event.lengthComputable) progress(Math.round(event.loaded / event.total * 100)) }
    xhr.onerror = () => reject(new Error('Cannot reach the backend. Check the server and API URL configuration.'))
    xhr.ontimeout = () => reject(new Error('Upload timed out. Try a smaller recording.'))
    xhr.onload = () => {
      let data
      try { data = JSON.parse(xhr.responseText) } catch { reject(new Error('The backend returned an invalid response.')); return }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data)
      else reject(new Error(data.detail || 'Upload failed. Please try again.'))
    }
    const form = new FormData()
    form.append('file', file); form.append('consent', String(consent)); xhr.send(form)
  })
}
