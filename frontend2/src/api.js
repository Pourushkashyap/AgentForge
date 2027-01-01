// Single place that talks to the AgentForge Flask backend (backend2).
// VITE_MOCK=1 (npm run demo) swaps in an in-browser fake backend.
import * as mock from './mock.js'

export const USE_MOCK = import.meta.env.VITE_MOCK === '1'
// Same-origin by default: in dev the Vite proxy forwards /api to the local
// backend; production builds set VITE_API_URL to the deployed backend.
const BASE = (import.meta.env.VITE_API_URL || '').replace(/\/+$/, '')
const TOKEN = import.meta.env.VITE_API_TOKEN || ''

const enc = (id) => encodeURIComponent(id)

async function req(path, { body, timeoutMs = 30000, ...opts } = {}) {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  let res
  try {
    res = await fetch(BASE + path, {
      ...opts,
      signal: opts.signal || controller.signal,
      headers: {
        ...(body ? { 'Content-Type': 'application/json' } : {}),
        ...(TOKEN ? { Authorization: `Bearer ${TOKEN}` } : {}),
      },
      body: body ? JSON.stringify(body) : undefined,
    })
  } catch (e) {
    if (e.name === 'AbortError') throw new Error('Request timed out — is the backend reachable?')
    throw e
  } finally {
    clearTimeout(timer)
  }
  const isJson = (res.headers.get('content-type') || '').includes('json')
  const data = isJson ? await res.json().catch(() => null) : await res.text()
  if (!res.ok) {
    const err = new Error((isJson && data?.error) || `HTTP ${res.status}`)
    err.status = res.status
    throw err
  }
  return data
}

const real = {
  health: () => req('/health'),
  list: async () => {
    const data = await req('/api/projects')
    if (!Array.isArray(data?.projects)) {
      const err = new Error('Unexpected response from the server while loading project history.')
      err.status = 502
      throw err
    }
    return data.projects
  },
  // idempotencyKey: reuse one key across retries of the SAME create intent
  // so a lost response cannot spawn a duplicate project (Phase 5).
  create: (requirements, options, idempotencyKey) =>
    req('/api/projects', {
      method: 'POST',
      body: { requirements, options, ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}) },
    }),
  get: (id) => req(`/api/projects/${enc(id)}`),
  del: (id) => req(`/api/projects/${enc(id)}`, { method: 'DELETE' }),
  resume: (id) => req(`/api/projects/${enc(id)}/resume`, { method: 'POST' }),
  startPreview: (id) => req(`/api/projects/${enc(id)}/preview`, { method: 'POST' }),
  stopPreview: (id) => req(`/api/projects/${enc(id)}/preview`, { method: 'DELETE' }),
  chat: async (id) => {
    const data = await req(`/api/projects/${enc(id)}/chat`)
    if (!Array.isArray(data?.messages)) {
      const err = new Error('Unexpected response while loading this conversation.')
      err.status = 502
      throw err
    }
    return data.messages
  },
  send: (id, message) => req(`/api/projects/${enc(id)}/chat`, { method: 'POST', body: { message } }),
  files: async (id) => (await req(`/api/projects/${enc(id)}/files`)).files,
  file: (id, path) => req(`/api/projects/${enc(id)}/files/${path.split('/').map(encodeURIComponent).join('/')}`),
  downloadUrl: (id) => `${BASE}/api/projects/${enc(id)}/download`,
}

export const api = USE_MOCK ? mock.api : real

// Full idea text is not returned by the list API (only 200 chars) -> keep it locally for "restart".
export const saveReq = (id, text) => localStorage.setItem('af:req:' + id, text)
export const getReq = (id) => localStorage.getItem('af:req:' + id)
export const DONE = ['completed', 'completed_with_warnings']
