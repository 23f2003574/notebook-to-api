import { dashboardFetch } from './dashboardApi'

// Release acceptance started from the dashboard (POST/GET/DELETE /api/release-checks).
export const FINISHED = new Set(['passed', 'incomplete', 'failed', 'cancelled', 'error', 'interrupted'])
export const isFinished = (status) => FINISHED.has(status)

const STATUS_TONES = {
  passed: 'passed', incomplete: 'warnings', failed: 'failed', error: 'failed', interrupted: 'warnings', cancelled: 'warnings',
  not_run: 'skipped', skipped: 'skipped', unverified: 'warnings', running: 'running', cancelling: 'running',
}
export const statusTone = (status) => STATUS_TONES[status] || 'warnings'

// A refusal as a sentence the panel can show: who may run it, or when to try again.
export function refusalMessage(status, detail) {
  if (status === 401 || status === 403) return 'Running a release check needs an admin key.'
  if (status === 429) return detail || 'Too many release checks are running; try again later.'
  if (status === 503) return detail || 'All compile slots are busy; try again shortly.'
  if (status === 404) return detail || 'The notebook was not found; upload it again.'
  return detail || `The dashboard answered ${status}.`
}

async function readTask(response) {
  const body = await response.json().catch(() => null)
  if (!response.ok) {
    const error = new Error(refusalMessage(response.status, typeof body?.detail === 'string' ? body.detail : null))
    error.status = response.status
    throw error
  }
  if (!body || typeof body.task_id !== 'string' || typeof body.status !== 'string' || !Array.isArray(body.stages)) {
    throw new Error('The dashboard sent an unexpected release-check reply.')
  }
  return body
}

// Recent checks of a notebook, newest first (GET /api/release-checks?notebook=&limit=): what the panel resumes after a
// reload, and its history.
export async function listReleaseChecks(notebook, { limit = 5, signal } = {}) {
  const query = new URLSearchParams({ limit: String(limit), ...(notebook ? { notebook } : {}) })
  const response = await dashboardFetch(`/api/release-checks?${query}`, { signal })
  const body = await response.json().catch(() => null)
  if (!response.ok) {
    const error = new Error(refusalMessage(response.status, typeof body?.detail === 'string' ? body.detail : null))
    error.status = response.status
    throw error
  }
  if (!body || !Array.isArray(body.checks)) throw new Error('The dashboard sent an unexpected release-check list.')
  return body.checks.filter((check) => check && typeof check.task_id === 'string' && Array.isArray(check.stages))
}

// "3 Jan, 14:05" for a check's start (seconds since the epoch), in the viewer's own time zone.
export const checkTime = (seconds) => (typeof seconds === 'number'
  ? new Date(seconds * 1000).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })
  : '')

// One notebook ({notebook}), or several released together as a project ({notebooks: [...]}, the panel's notebook
// first); `reproducible` also compiles twice and compares the builds.
export async function startReleaseCheck(notebook, { live = true, reproducible = false, together = [], signal } = {}) {
  const others = together.filter((name) => name && name !== notebook)
  const target = others.length ? { notebooks: [notebook, ...others] } : { notebook }
  return readTask(await dashboardFetch('/api/release-checks', {
    method: 'POST', signal, headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...target, live, ...(reproducible ? { reproducible: true } : {}) }),
  }))
}

// The other uploaded notebooks, which a project release can include (GET /api/notebooks).
export async function listUploadedNotebooks({ signal } = {}) {
  const response = await dashboardFetch('/api/notebooks', { signal })
  const body = await response.json().catch(() => null)
  if (!response.ok || !body || !Array.isArray(body.notebooks)) return []
  return body.notebooks.map((n) => n?.filename).filter((name) => typeof name === 'string')
}

export async function getReleaseCheck(taskId, { signal } = {}) {
  return readTask(await dashboardFetch(`/api/release-checks/${encodeURIComponent(taskId)}`, { signal }))
}

export async function cancelReleaseCheck(taskId) {
  return readTask(await dashboardFetch(`/api/release-checks/${encodeURIComponent(taskId)}`, { method: 'DELETE' }))
}
