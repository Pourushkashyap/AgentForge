import { useCallback, useEffect, useRef, useState } from 'react'
import { api, DONE, getReq, saveReq, USE_MOCK } from './api'
import useProject from './useProject'
import Sidebar from './components/Sidebar'
import Toolbar from './components/Toolbar'
import Canvas from './components/Canvas'
import Preview from './components/Preview'
import ChatPanel from './components/ChatPanel'
import { Btn, DEFAULT_OPTS, Icon, IconBtn, Spinner, StatusPill, Toast, UserAvatar, copyText, projectTitle } from './components/ui'

const wide = () => window.innerWidth >= 1024
const pidOf = (p) => p?.project_id || p?.id

// One logical project = one sidebar entry, keyed by its stable project_id.
function mergeProject(ps, p) {
  if (!p || !pidOf(p)) return ps
  return ps.some((x) => pidOf(x) === pidOf(p))
    ? ps.map((x) => (pidOf(x) === pidOf(p) ? { ...x, ...p } : x))
    : [p, ...ps]
}
function dedupeList(list) {
  const seen = new Set()
  return (Array.isArray(list) ? list : []).filter((p) => {
    const id = pidOf(p)
    if (!id || seen.has(id)) return false
    seen.add(id)
    return true
  })
}

export default function App() {
  const [projects, setProjects] = useState([])
  const [activeId, setActiveId] = useState(null)
  const [sidebar, setSidebar] = useState(wide())
  const [chatOpen, setChatOpen] = useState(true)
  const [mobileView, setMobileView] = useState('chat')   // phones: 'chat' | 'studio'
  const [tab, setTab] = useState('flow')                // 'flow' | 'preview' | 'code'
  const [opts, setOpts] = useState(DEFAULT_OPTS)
  const [online, setOnline] = useState(true)
  const [listError, setListError] = useState('')
  const [creating, setCreating] = useState(false)
  const [resuming, setResuming] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState(null)   // project awaiting confirmation
  const [deleting, setDeleting] = useState(false)
  const [deleteError, setDeleteError] = useState('')
  const [notice, setNotice] = useState('')
  const [reload, setReload] = useState(0)
  const [toast, setToast] = useState('')
  const toastTimer = useRef(null)
  const { job, chat, setChat, refresh, error, chatError } = useProject(activeId)

  const flash = useCallback((msg) => {
    setToast(msg); clearTimeout(toastTimer.current)
    toastTimer.current = setTimeout(() => setToast(''), 2200)
  }, [])
  const copy = useCallback(async (text, label = 'Copied') => flash((await copyText(text)) ? label : 'Copy failed'), [flash])

  const restoredRef = useRef(false)
  const loadList = useCallback(() => api.list().then((l) => {
    const clean = dedupeList(l)
    setProjects(clean); setOnline(true); setListError('')
    // Restore the last active project (backend list is authoritative for
    // the projects themselves; only the "which one was open" pointer is local).
    if (!restoredRef.current) {
      restoredRef.current = true
      const last = localStorage.getItem('af:lastProject')
      if (last && clean.some((p) => pidOf(p) === last)) setActiveId(last)
    }
  }).catch((e) => {
    setOnline(false)
    setListError(e.message || 'Could not load your project history.')
  }), [])
  useEffect(() => { loadList() }, [loadList])

  useEffect(() => {
    const h = (e) => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'b') { e.preventDefault(); setSidebar((s) => !s) } }
    window.addEventListener('keydown', h)
    return () => window.removeEventListener('keydown', h)
  }, [])

  useEffect(() => {
    if (job) setProjects((ps) => mergeProject(ps, job))
  }, [job])

  const lastStatus = chat.at(-1)?.status
  useEffect(() => { if (lastStatus === 'done') setReload((r) => r + 1) }, [lastStatus, chat.length])

  const done = job && DONE.includes(job.status)
  const codeReady = !!job?.result?.project_root

  const open = (id) => {
    setActiveId(id); setNotice(''); setTab('flow'); setMobileView('studio')
    if (id) localStorage.setItem('af:lastProject', id)
    if (!wide()) setSidebar(false)
  }
  const newProject = () => { setActiveId(null); setNotice(''); setTab('flow'); setMobileView('chat'); if (!wide()) setSidebar(false) }

  // One idempotency key per create *intent*: retries of the same submit
  // (same text + options) reuse it, so a lost response cannot duplicate
  // the project. A successful create (or an edited idea) rotates the key.
  const pendingCreate = useRef(null)
  function createKeyFor(text, options) {
    const fingerprint = text + JSON.stringify(options)
    if (!pendingCreate.current || pendingCreate.current.fingerprint !== fingerprint) {
      const key = (crypto.randomUUID ? crypto.randomUUID() : `k-${Date.now()}-${Math.random()}`)
      pendingCreate.current = { key, fingerprint }
    }
    return pendingCreate.current.key
  }

  async function generate(requirements) {
    setCreating(true); setNotice('')
    try {
      const j = await api.create(requirements, opts, createKeyFor(requirements, opts))
      pendingCreate.current = null
      saveReq(j.id, requirements)
      setProjects((ps) => mergeProject(ps, j))
      open(j.id)
    } catch (e) { setNotice(e.message) }
    setCreating(false)
  }

  async function rebuild(p) {
    const text = getReq(p.id) || p.requirements_preview
    if (!text) return flash('No idea text saved for this project')
    setCreating(true); setNotice('')
    try {
      // Rebuild is an explicit new run: no idempotency key, always fresh.
      const j = await api.create(text, p.options || opts)
      saveReq(j.id, text); setProjects((ps) => mergeProject(ps, j)); open(j.id)
    } catch (e) { setNotice(e.message) }
    setCreating(false)
  }

  async function resume() {
    if (resuming || !activeId) return
    setResuming(true); setNotice('')
    try {
      // Resume continues the SAME project from its checkpoint. It must
      // never silently create a replacement project (that was the old
      // fallback and the main source of duplicate sidebar entries).
      await api.resume(activeId)
    } catch (e) {
      setNotice(e.status === 409
        ? 'This build has no saved checkpoint to resume from. Use "Start over" to begin again.'
        : e.message)
    }
    await refresh(); setResuming(false)
  }

  const requestDelete = (p) => { setDeleteTarget(p); setDeleteError('') }

  async function confirmDelete() {
    if (deleting || !deleteTarget) return  // duplicate requests are ignored
    const id = pidOf(deleteTarget)
    const name = projectTitle(deleteTarget)
    setDeleting(true); setDeleteError('')
    try {
      await api.del(id)
      setProjects((ps) => ps.filter((p) => pidOf(p) !== id))
      if (activeId === id) {
        if (localStorage.getItem('af:lastProject') === id) localStorage.removeItem('af:lastProject')
        newProject()
      }
      setDeleteTarget(null)
      flash(`Deleted “${name}”`)
    } catch (e) {
      setDeleteError(e.message || 'Deletion failed. Please try again.')
    }
    setDeleting(false)
  }

  // Escape cancels the confirmation (never deletes); backdrop clicks do not dismiss it.
  useEffect(() => {
    if (!deleteTarget) return
    const h = (e) => { if (e.key === 'Escape' && !deleting) setDeleteTarget(null) }
    window.addEventListener('keydown', h)
    return () => window.removeEventListener('keydown', h)
  }, [deleteTarget, deleting])

  async function send(text) {
    setNotice('')
    setChat((c) => [...c, { id: 'tmp-u', role: 'user', content: text }, { id: 'tmp-a', role: 'assistant', content: '', status: 'working', changed: [] }])
    try { await api.send(activeId, text) } catch (e) { setNotice(e.message); setChat((c) => c.filter((m) => !m.id.startsWith('tmp-'))) }
    refresh()
  }

  // Preview & Run: jump to the preview tab and start the servers if they are not running
  async function previewRun() {
    setTab('preview'); setMobileView('studio')
    if (done && !['ready', 'installing', 'starting'].includes(job.preview?.status || 'idle')) {
      try { await api.startPreview(activeId) } catch (e) { setNotice(e.message) }
      refresh()
    }
  }

  return (
    <div className="flex h-full flex-col overflow-hidden">
      <div className="relative flex min-h-0 flex-1">
        {sidebar && <div className="fixed inset-0 z-20 bg-black/70 lg:hidden" onClick={() => setSidebar(false)} aria-hidden="true" />}
        <Sidebar open={sidebar} projects={projects} activeId={activeId} online={online} listError={listError}
          onSelect={open} onNew={newProject} onRebuild={rebuild} onDeleteProject={requestDelete} onRetry={loadList} onClose={() => setSidebar(false)} />

        <main className="flex min-w-0 flex-1">
          <section className={`min-w-0 flex-1 flex-col ${mobileView === 'chat' ? 'hidden lg:flex' : 'flex'}`}>
            <header className="flex flex-wrap items-center gap-x-3 gap-y-2 px-5 pb-3 pt-4">
              {!sidebar && <IconBtn icon="sidebar" title="Open sidebar (Ctrl+B)" onClick={() => setSidebar(true)} />}
              <h1 className="min-w-0 truncate font-display text-xl font-semibold sm:text-2xl">{job && activeId ? projectTitle(job) : 'AgentForge Studio'}</h1>
              {job && activeId && <StatusPill status={job.status} />}
              {USE_MOCK && <span className="rounded-full border border-brand/40 bg-brand/10 px-2 py-0.5 text-xs font-medium text-brand-light">Demo</span>}
              <div className="ml-auto flex items-center gap-2">
                <Btn variant="primary" className="rounded-full" icon="play" disabled={!activeId} onClick={previewRun}>Preview &amp; Run</Btn>
                <Btn variant="outline" className="rounded-full" onClick={newProject}>Clear</Btn>
                <Btn variant="outline" className="hidden rounded-full sm:inline-flex" disabled={!activeId || creating} onClick={() => job && rebuild(job)}>Rebuild</Btn>
                {!chatOpen && <IconBtn icon="chat" title="Open Agent Chat" className="hidden lg:inline-flex" onClick={() => setChatOpen(true)} />}
                <UserAvatar className="hidden h-9 w-9 sm:flex" />
              </div>
            </header>
            <Toolbar opts={opts} setOpts={setOpts} tab={tab} setTab={setTab} codeReady={codeReady} />
            {tab === 'flow'
              ? <Canvas job={activeId ? job : null} resuming={resuming} onResume={resume} onRebuild={() => job && rebuild(job)} onCopy={copy} />
              : <Preview key={activeId || 'none'} id={activeId} job={activeId ? job : null} view={tab} reload={reload} refresh={refresh} onCopy={copy} />}
          </section>

          <ChatPanel key={activeId || 'new'} className={`${mobileView === 'chat' ? 'flex' : 'hidden'} ${chatOpen ? 'lg:flex' : 'lg:hidden'} w-full lg:w-[360px] lg:shrink-0`}
            id={activeId} job={activeId ? job : null} chat={chat} error={notice || error} chatError={chatError} creating={creating} resuming={resuming}
            online={online} onRetry={loadList} onRetryChat={refresh} onGenerate={generate} onSend={send} onResume={resume} onRebuild={() => job && rebuild(job)}
            onShowPreview={previewRun} onCopy={copy} onCollapse={() => setChatOpen(false)} onMenu={() => setSidebar(true)} />
        </main>
      </div>

      <nav className="flex border-t border-seam bg-steel lg:hidden" aria-label="Switch view">
        {[['studio', 'flow', 'Studio'], ['chat', 'chat', 'Agent Chat']].map(([k, icon, l]) => (
          <button key={k} onClick={() => setMobileView(k)} aria-pressed={mobileView === k}
            className={`flex flex-1 items-center justify-center gap-2 py-3 text-sm font-medium ${mobileView === k ? 'text-brand-light' : 'text-mist'}`}><Icon n={icon} />{l}</button>
        ))}
      </nav>
      {deleteTarget && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
          <div aria-hidden="true" className="absolute inset-0 bg-black/70" />
          <div role="alertdialog" aria-modal="true" aria-labelledby="delete-title" aria-describedby="delete-desc"
            className="relative w-full max-w-[400px] rounded-2xl border border-seam bg-steel p-5 shadow-2xl shadow-black/60">
            <div className="flex items-center gap-3">
              <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl border border-red-500/25 bg-red-500/10 text-red-400">
                <Icon n="trash" className="h-4 w-4" />
              </span>
              <div className="min-w-0">
                <h2 id="delete-title" className="font-display text-base font-semibold">Delete Project</h2>
                <p className="mt-0.5 truncate text-[13px] text-fog">{projectTitle(deleteTarget)}</p>
              </div>
            </div>
            <p id="delete-desc" className="mt-3.5 text-[13px] leading-relaxed text-mist">
              This will permanently delete the project, its generated files and
              its chat history. This action cannot be undone.
            </p>
            {deleteError && (
              <p role="alert" className="mt-3 rounded-lg border border-bad/40 bg-bad/10 p-2.5 text-[13px] text-bad">{deleteError}</p>
            )}
            <div className="mt-5 flex justify-end gap-2">
              <Btn variant="outline" size="sm" autoFocus disabled={deleting} onClick={() => setDeleteTarget(null)}>Cancel</Btn>
              <button type="button" disabled={deleting} onClick={confirmDelete}
                className="inline-flex items-center gap-1.5 rounded-lg bg-red-600 px-3.5 py-1.5 text-[13px] font-medium text-white transition hover:bg-red-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-red-400/70 disabled:cursor-not-allowed disabled:opacity-50">
                {deleting ? <><Spinner className="h-3.5 w-3.5" /> Deleting…</> : 'Delete Permanently'}
              </button>
            </div>
          </div>
        </div>
      )}
      <Toast msg={toast} />
    </div>
  )
}
