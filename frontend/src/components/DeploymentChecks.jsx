import { useEffect, useState } from 'react'
import { dashboardFetch } from '../dashboardApi'

const TONES = { passed: 'text-emerald-300', warnings: 'text-amber-300', failed: 'text-red-300' }
const IMPORT_LABELS = {
  passed: 'Imported inside the sandbox',
  failed: 'Import failed',
  unverified: 'Import not verified on this host',
  unavailable: 'Import check could not run',
  not_run: 'Import not checked',
}

export function importSummary(validation) {
  const entry = (validation || []).find((item) => item && item.stage === 'sandbox_import')
  if (!entry) return { label: 'No validation recorded', tone: 'warnings', where: null, message: null }
  const tone = entry.status === 'passed' ? 'passed' : entry.status === 'failed' ? 'failed' : 'warnings'
  const where = entry.cell ? `code cell ${entry.cell}, line ${entry.line}` : null
  return { label: IMPORT_LABELS[entry.status] || entry.status, tone, where, message: entry.status === 'passed' ? null : entry.message }
}

// GET /api/deployment-checks: the compile's recorded validation and the static preflight of the deployment files,
// refreshed whenever a compile finishes.
export default function DeploymentChecks({ notebook, refreshKey }) {
  const [state, setState] = useState({ status: 'loading', body: null })
  useEffect(() => {
    let active = true
    const controller = new AbortController()
    ;(async () => {
      try {
        const query = notebook ? `?notebook=${encodeURIComponent(notebook)}` : ''
        const response = await dashboardFetch(`/api/deployment-checks${query}`, { signal: controller.signal })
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
  }, [notebook, refreshKey])

  if (state.status === 'loading') return <p className="text-slate-400 text-sm" data-testid="deployment-checks-loading">Checking the deployment…</p>
  if (state.status === 'error') return <p className="text-slate-400 text-sm" data-testid="deployment-checks-error">Deployment checks are unavailable.</p>
  const { body } = state
  const imported = importSummary(body.validation)
  const errors = body.preflight.findings.filter((f) => f.severity === 'error')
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
    </section>
  )
}
