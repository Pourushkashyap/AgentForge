import { useEffect, useMemo, useState } from 'react'
import { USE_MOCK } from '../api'
import { DOT, Icon, IconBtn, Logo, ago, projectTitle } from './ui'

const FILTERS = [['all', 'All'], ['running', 'Running'], ['done', 'Done'], ['failed', 'Failed']]
const bucket = (s) => (['queued', 'running'].includes(s) ? 'running' : s === 'failed' ? 'failed' : 'done')
const label = (s) => ({ queued: 'Queued', running: 'Building', completed: 'Ready', completed_with_warnings: 'Warnings', failed: 'Failed' }[s] || String(s ?? 'Unknown').replace(/_/g, ' '))
const pidOf = (p) => p?.project_id || p?.id

export default function Sidebar({ open, projects, activeId, online, listError, onSelect, onNew, onRebuild, onDeleteProject, onRetry, onClose }) {
  const [q, setQ] = useState('')
  const [filter, setFilter] = useState('all')
  // Row dropdown: rendered OUTSIDE the scrollable nav (fixed positioning
  // from the button's rect) so it can never be clipped by the sidebar.
  const [menu, setMenu] = useState(null)  // { id, project, style }

  useEffect(() => {
    if (!menu) return
    const onKey = (e) => { if (e.key === 'Escape') setMenu(null) }
    const onResize = () => setMenu(null)
    window.addEventListener('keydown', onKey)
    window.addEventListener('resize', onResize)
    return () => {
      window.removeEventListener('keydown', onKey)
      window.removeEventListener('resize', onResize)
    }
  }, [menu])

  const toggleMenu = (p, e) => {
    const id = pidOf(p)
    if (menu?.id === id) { setMenu(null); return }
    const r = e.currentTarget.getBoundingClientRect()
    const W = 200, H = 56
    const left = Math.max(8, Math.min(r.right - W, window.innerWidth - W - 8))
    const below = r.bottom + 6
    const top = below + H > window.innerHeight - 8 ? Math.max(8, r.top - H - 6) : below
    setMenu({ id, project: p, style: { top, left } })
  }

  // Defense in depth: never render the same project twice, whatever the
  // payload contained (backend idempotency is the primary guarantee).
  const unique = useMemo(() => {
    const seen = new Set()
    return (Array.isArray(projects) ? projects : []).filter((p) => {
      const id = pidOf(p)
      if (!id || seen.has(id)) return false
      seen.add(id)
      return true
    })
  }, [projects])

  const shown = useMemo(() => unique.filter((p) =>
    (filter === 'all' || bucket(p.status) === filter) &&
    projectTitle(p).toLowerCase().includes(q.trim().toLowerCase())), [unique, q, filter])

  return (
    <>
    <aside aria-label="Projects" className={`absolute z-30 h-full shrink-0 overflow-hidden bg-steel transition-all duration-300 lg:relative ${open ? 'w-64 border-r border-seam' : 'w-0'}`}>
      <div className="relative flex h-full w-64 flex-col">
        <div className="pointer-events-none absolute inset-x-0 bottom-0 h-64 bg-[radial-gradient(circle_at_0%_100%,rgba(139,92,246,0.38),transparent_65%)]" aria-hidden="true" />

        <div className="relative flex items-center gap-2.5 px-4 pb-4 pt-5">
          <Logo className="h-8 w-8" />
          <span className="font-display text-lg font-semibold tracking-tight">AgentForge</span>
          <IconBtn icon="left" title="Close sidebar (Ctrl+B)" className="ml-auto" onClick={onClose} />
        </div>

        <div className="relative px-3">
          <button onClick={onNew} aria-current={!activeId ? 'page' : undefined}
            className={`flex w-full items-center gap-3 rounded-xl px-3 py-2.5 text-sm font-medium transition ${!activeId ? 'bg-gradient-to-r from-brand to-brand-deep text-white shadow-glow' : 'text-mist hover:bg-plate hover:text-fog'}`}>
            <Icon n="plus" className="h-5 w-5" />New project
          </button>

          <p className="mb-2 mt-5 px-1 text-sm font-medium text-fog">Projects</p>
          <div className="relative">
            <Icon n="search" className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-mist" />
            <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search projects" aria-label="Search projects"
              className="w-full rounded-xl border border-seam bg-ink/70 py-2 pl-9 pr-3 text-sm placeholder:text-mist/70 focus:border-brand/70" />
          </div>
          <div className="mt-3 flex gap-1" role="tablist" aria-label="Filter projects">
            {FILTERS.map(([k, l]) => (
              <button key={k} role="tab" aria-selected={filter === k} onClick={() => setFilter(k)}
                className={`rounded-full px-2.5 py-1 text-xs font-medium transition ${filter === k ? 'bg-brand/20 text-brand-light' : 'text-mist hover:text-fog'}`}>{l}</button>
            ))}
          </div>
        </div>

        <nav onScroll={() => menu && setMenu(null)} className="relative mt-3 flex-1 space-y-0.5 overflow-y-auto px-2 pb-4">
          {listError && unique.length === 0 && (
            <div role="alert" className="rounded-xl border border-bad/40 bg-bad/10 p-3">
              <p className="text-sm font-medium text-bad">Couldn’t load your project history</p>
              <p className="mt-1 whitespace-pre-wrap text-xs text-mist">{listError}</p>
              <button onClick={onRetry} className="mt-2 rounded-lg bg-plate px-2.5 py-1 text-xs font-medium text-fog hover:bg-seam">Retry</button>
            </div>
          )}
          {!listError && unique.length === 0 && <p className="px-3 py-2 text-sm text-mist">No projects yet. Describe an idea in Agent Chat to start your first build.</p>}
          {unique.length > 0 && shown.length === 0 && <p className="px-3 py-2 text-sm text-mist">No projects match.</p>}
          {shown.map((p) => (
            <div key={pidOf(p)} className="group relative">
              <button onClick={() => onSelect(p.id)} aria-current={p.id === activeId ? 'page' : undefined}
                className={`w-full rounded-xl px-3 py-2 text-left transition ${p.id === activeId ? 'bg-plate shadow-[inset_2px_0_0_#8B5CF6]' : 'hover:bg-plate/60'}`}>
                <span className="flex items-center gap-2">
                  <span className={`h-2 w-2 shrink-0 rounded-full ${DOT[p.status] || 'bg-mist'}`} />
                  <span className="truncate pr-16 text-sm">{projectTitle(p)}</span>
                </span>
                <span className="mt-0.5 flex gap-2 pl-4 text-xs text-mist">
                  <span>{label(p.status)}</span><span className="text-mist/60">{ago(p.created_at)}</span>
                </span>
              </button>
              <button type="button" title="Project options" aria-haspopup="menu" aria-expanded={menu?.id === pidOf(p)}
                aria-label={`Options for ${projectTitle(p)}`}
                onClick={(e) => { e.stopPropagation(); toggleMenu(p, e) }}
                className="absolute right-9 top-[5px] flex h-7 w-7 items-center justify-center rounded-lg border border-transparent text-mist opacity-0 transition hover:border-seam hover:bg-plate hover:text-fog focus-visible:opacity-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/70 group-hover:opacity-100 [@media(hover:none)]:opacity-100">
                <Icon n="more" className="h-4 w-4" />
              </button>
              <IconBtn icon="refresh" title="Rebuild with the same idea" onClick={() => onRebuild(p)}
                className="absolute right-1.5 top-1.5 h-7 w-7 opacity-0 transition focus:opacity-100 group-hover:opacity-100 [@media(hover:none)]:opacity-100" />
            </div>
          ))}
        </nav>

        <div className="relative flex items-center gap-2 border-t border-seam/70 px-4 py-3 text-xs text-mist">
          <span className={`h-2 w-2 rounded-full ${USE_MOCK ? 'bg-warn' : online ? 'bg-ok' : 'bg-bad'}`} />
          <span>{USE_MOCK ? 'Demo mode, no backend' : online ? 'Backend connected' : 'Backend offline'}</span>
          {!USE_MOCK && !online && <button onClick={onRetry} className="ml-auto rounded px-1.5 py-0.5 text-brand-light hover:bg-plate">Retry</button>}
          {(USE_MOCK || online) && <span className="ml-auto">{unique.length} {unique.length === 1 ? 'project' : 'projects'}</span>}
        </div>
      </div>
    </aside>

    {menu && (
      <>
        <button aria-hidden="true" tabIndex={-1} onClick={() => setMenu(null)}
          className="fixed inset-0 z-40 cursor-default" />
        <div role="menu" aria-label="Project options" style={menu.style}
          className="fixed z-50 w-[200px] rounded-[10px] border border-seam bg-steel p-1 shadow-lg shadow-black/50">
          <button role="menuitem" autoFocus
            onClick={() => { const p = menu.project; setMenu(null); onDeleteProject?.(p) }}
            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-[13px] font-medium text-red-400 transition hover:bg-red-500/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-red-400/60">
            <Icon n="trash" className="h-3.5 w-3.5 shrink-0 text-red-400" /> Delete Project
          </button>
        </div>
      </>
    )}
    </>
  )
}
