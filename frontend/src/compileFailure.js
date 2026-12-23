// What the dashboard says about a compile the backend refused or accepted with reservations.
export function locationText(location) {
  if (!location || typeof location !== 'object' || location.cell == null || location.line == null) return ''
  const source = typeof location.source === 'string' && location.source ? `: ${location.source.slice(0, 120)}` : ''
  return `code cell ${location.cell}, line ${location.line}${source}`
}

export function failureLines(body, detail) {
  const lines = ['❌ Compilation failed: ' + detail]
  const where = locationText(body?.failure_location)
  if (where) lines.push('📍 At ' + where)
  if (body?.error === 'notebook_import_failed') {
    lines.push('ℹ️ The notebook compiled but cannot be imported, so every endpoint would fail. Fix its top-level code, or tick “Compile anyway”.')
  } else if (body?.error === 'import_validation_unavailable') {
    lines.push('ℹ️ The compiled app could not be checked, so nothing is known about it and it was not accepted.')
  } else if (typeof body?.hint === 'string' && body.hint) {
    lines.push('ℹ️ ' + body.hint)
  }
  return lines
}

export function unverifiedLines(validation, location) {
  const where = locationText(location)
  return ['⚠️ Compiled, but not verified: ' + validation.reason + (where ? ` (${where})` : '')]
}
