// What the dashboard says about the sandbox import a compile recorded (GET /api/deployment-checks "validation").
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

// The checks `notebook-to-api validate-project` runs (GET /api/deployment-checks "project"), most urgent first.
// Checks about the dashboard's own host (its environment, its tools) are kept apart: they never decide the status.
const CHECK_ORDER = { fail: 0, warn: 1, pass: 2, skip: 3 }
export const CHECK_TONES = { fail: 'failed', warn: 'warnings', pass: 'passed', skip: 'skipped' }

export function projectChecks(project) {
  const checks = Array.isArray(project?.checks) ? project.checks.filter((c) => c && typeof c.check === 'string') : []
  const hostOnly = new Set(Array.isArray(project?.host_only_checks) ? project.host_only_checks : [])
  const sorted = [...checks].sort((a, b) => (CHECK_ORDER[a.status] ?? 4) - (CHECK_ORDER[b.status] ?? 4))
  const app = sorted.filter((c) => !hostOnly.has(c.check))
  const host = sorted.filter((c) => hostOnly.has(c.check))
  const count = (status) => app.filter((c) => c.status === status).length
  return { app, host, failed: count('fail'), warned: count('warn'), passed: count('pass'), skipped: count('skip') }
}
