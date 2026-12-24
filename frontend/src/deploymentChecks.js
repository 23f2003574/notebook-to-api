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
