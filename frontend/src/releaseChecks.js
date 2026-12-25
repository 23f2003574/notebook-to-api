import { dashboardFetch } from './dashboardApi'

// Release acceptance started from the dashboard (POST/GET/DELETE /api/release-checks).
export const FINISHED = new Set(['passed', 'failed', 'cancelled', 'error', 'interrupted'])
export const isFinished = (status) => FINISHED.has(status)

const STATUS_TONES = {
  passed: 'passed', failed: 'failed', error: 'failed', interrupted: 'warnings', cancelled: 'warnings',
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

export async function startReleaseCheck(notebook, { live = true, signal } = {}) {
  return readTask(await dashboardFetch('/api/release-checks', {
    method: 'POST', signal, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ notebook, live }),
  }))
}

export async function getReleaseCheck(taskId, { signal } = {}) {
  return readTask(await dashboardFetch(`/api/release-checks/${encodeURIComponent(taskId)}`, { signal }))
}

export async function cancelReleaseCheck(taskId) {
  return readTask(await dashboardFetch(`/api/release-checks/${encodeURIComponent(taskId)}`, { method: 'DELETE' }))
}
