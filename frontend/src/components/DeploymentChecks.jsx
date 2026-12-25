import { useEffect, useState } from 'react'
import { dashboardFetch } from '../dashboardApi'
import { CHECK_TONES, importSummary, projectChecks } from '../deploymentChecks'

const TONES = { passed: 'text-emerald-300', warnings: 'text-amber-300', failed: 'text-red-300', skipped: 'text-slate-400' }
// GET /api/deployment-checks: the compile's recorded validation and the static preflight of the deployment files,
// refreshed whenever a compile finishes.
export default function DeploymentChecks({ notebook, refreshKey }) {
  const [state, setState] = useState({ status: 'loading', body: null })
  const [rerun, setRerun] = useState({ count: 0, note: null })
  useEffect(() => {
    let active = true
    const controller = new AbortController()
    ;(async () => {
      try {
        const params = [notebook && `notebook=${encodeURIComponent(notebook)}`, rerun.count > 0 && 'refresh=true'].filter(Boolean)
        const query = params.length ? `?${params.join('&')}` : ''
        const response = await dashboardFetch(`/api/deployment-checks${query}`, { signal: controller.signal })
        if (rerun.count > 0 && (response.status === 403 || response.status === 503)) {
          // the re-run needs a compile-scope key and a free compile slot; the earlier answer stays on screen
          if (active) setRerun((r) => ({ ...r, note: response.status === 403 ? 'Re-running the checks needs a compile key.' : 'All compile slots are busy; try again shortly.' }))
          if (active) setState((s) => (s.body ? { ...s, status: 'ready' } : { status: 'error', body: null }))
          return
        }
        if (!response.ok) throw new Error(String(response.status))
        const body = await response.json()
        // anything but the documented shape is treated as unavailable rather than half-rendered
        if (!body || typeof body.status !== 'string' || !Array.isArray(body?.preflight?.findings)) throw new Error('unexpected reply')
        if (active) setState({ status: 'ready', body })
      } catch {
        if (active) setState({ status: 'error', body: null })
      }
    })()
    return () => { active = false; controller.abort() }
  }, [notebook, refreshKey, rerun.count])

  if (state.status === 'loading' && !state.body) return <p className="text-slate-400 text-sm" data-testid="deployment-checks-loading">Checking the deployment…</p>
  if (state.status === 'error') return <p className="text-slate-400 text-sm" data-testid="deployment-checks-error">Deployment checks are unavailable.</p>
  const { body } = state
  const imported = importSummary(body.validation)
  const errors = body.preflight.findings.filter((f) => f.severity === 'error')
  const project = projectChecks(body.project)
  return (
    <section aria-labelledby="deployment-checks-title" data-testid="deployment-checks" className="space-y-2 text-sm">
      <h3 id="deployment-checks-title" className="text-slate-200 font-medium">
        Deployment checks: <span className={TONES[body.status]} data-testid="deployment-checks-status">{body.status}</span>
      </h3>
      <p data-testid="deployment-checks-import">
        <span className={TONES[imported.tone]}>{imported.label}</span>
        {imported.where && <span className="ml-2 text-slate-400">({imported.where})</span>}
        {imported.message && <span className="block text-slate-400">{imported.message}</span>}
      </p>
      <p className="text-slate-400" data-testid="deployment-checks-preflight">
        Preflight: {body.preflight.errors} error(s), {body.preflight.warnings} warning(s)
      </p>
      {errors.length > 0 && (
        <ul className="list-disc pl-5 text-red-300" data-testid="deployment-checks-errors">
          {errors.map((f) => <li key={`${f.file}:${f.code}`}>{f.file}: {f.message}</li>)}
        </ul>
      )}
      {project.app.length > 0 && (
        <div data-testid="deployment-checks-project" className="space-y-1">
          <p className="text-slate-400" data-testid="deployment-checks-project-summary">
            Project checks: {project.failed} failed, {project.warned} warning(s), {project.passed} passed
            {project.skipped > 0 && `, ${project.skipped} skipped`}
          </p>
          <ul className="space-y-1" aria-label="Project checks">
            {project.app.map((c) => (
              <li key={c.check} data-testid="deployment-check" data-status={c.status}>
                <span className={TONES[CHECK_TONES[c.status]] || 'text-slate-400'}>{CHECK_TONES[c.status] || c.status}</span>
                <span className="ml-2 text-slate-200">{c.check}</span>
                {c.status !== 'pass' && c.message && <span className="block pl-4 text-slate-400">{c.message}</span>}
              </li>
            ))}
          </ul>
          {project.host.length > 0 && (
            <details className="text-slate-400" data-testid="deployment-checks-host">
              <summary>About this dashboard host (not part of the verdict)</summary>
              <ul className="pl-4">
                {project.host.map((c) => <li key={c.check}>{c.check}: {c.message}</li>)}
              </ul>
            </details>
          )}
        </div>
      )}
      <p className="text-slate-500 text-xs flex items-center gap-2">
        {body.cached && <span data-testid="deployment-checks-cached">Kept from the last run (nothing changed since).</span>}
        <button type="button" className="underline hover:text-slate-300 disabled:opacity-50" data-testid="deployment-checks-rerun"
          disabled={state.status === 'loading'} onClick={() => { setState((s) => ({ ...s, status: 'loading' })); setRerun((r) => ({ count: r.count + 1, note: null })) }}>
          {state.status === 'loading' ? 'Re-running…' : 'Re-run checks'}
        </button>
        {rerun.note && <span className="text-amber-300" data-testid="deployment-checks-rerun-note">{rerun.note}</span>}
      </p>
    </section>
  )
}
