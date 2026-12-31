import { useCallback, useEffect, useRef, useState } from 'react'
import { api, DONE } from './api'

const TERMINAL = ['completed', 'completed_with_warnings', 'failed']

// Polls one project: job status/steps/events/preview + (after build) the HITL chat.
// Polling stops once the project reaches a terminal state with no preview
// transition in flight; callers restart it via refresh().
export default function useProject(id) {
  const [job, setJob] = useState(null)
  const [chat, setChat] = useState([])
  const [error, setError] = useState('')
  const [chatError, setChatError] = useState('')
  const [wake, setWake] = useState(0)
  const cur = useRef(id)
  cur.current = id

  const load = useCallback(async () => {
    if (!id) return null
    let j
    try {
      j = await api.get(id)
    } catch (e) {
      if (cur.current === id) setError(e.message)
      return null
    }
    if (cur.current !== id) return null
    setJob(j)
    setError('')
    let c = null
    if (DONE.includes(j.status)) {
      try {
        c = await api.chat(id)
        if (cur.current === id) setChatError('')
      } catch (e) {
        c = null // never discard a good job fetch, but DO surface the failure
        if (cur.current === id) setChatError(e.message || 'Could not load conversation history.')
      }
    }
    if (cur.current !== id) return { j, c }
    if (c) setChat(c)
    return { j, c }
  }, [id])

  const stoppedRef = useRef(false)
  const refresh = useCallback(async () => {
    const r = await load()
    if (stoppedRef.current) { stoppedRef.current = false; setWake((w) => w + 1) }
    return r
  }, [load])

  useEffect(() => {
    setJob(null); setChat([]); setError(''); setChatError('')
    stoppedRef.current = false
    if (!id) return
    let stop = false, timer, errors = 0
    const loop = async () => {
      const r = await load()
      if (stop) return
      errors = r ? 0 : errors + 1
      const busy = r && (['queued', 'running'].includes(r.j.status)
        || ['installing', 'starting'].includes(r.j.preview?.status)
        || (r.c || []).some((m) => m.status === 'working'))
      const terminal = r && TERMINAL.includes(r.j.status) && !busy
      if (terminal) { stoppedRef.current = true; return }  // no infinite idle polling
      const delay = !r ? Math.min(3000 * 2 ** errors, 30000) : busy ? 1200 : 4000
      timer = setTimeout(loop, delay)
    }
    loop()
    return () => { stop = true; clearTimeout(timer) }
  }, [id, load, wake])

  return { job, chat, setChat, refresh, error, chatError }
}
