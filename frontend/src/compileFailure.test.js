import { describe, expect, it } from 'vitest'

import { failureLines, locationText, unverifiedLines } from './compileFailure'

describe('compile failure text', () => {
  it('has no location when the backend sent none', () => {
    expect(locationText(null)).toBe('')
    expect(failureLines(undefined, 'x')).toEqual(['❌ Compilation failed: x'])
  })

  it('adds the location and the next step for an import failure', () => {
    const lines = failureLines({ error: 'notebook_import_failed', failure_location: { cell: 3, line: 2, source: 'x = 1' } }, 'boom')
    expect(lines[1]).toBe('📍 At code cell 3, line 2: x = 1')
    expect(lines[2]).toMatch(/Compile anyway/)
  })

  it('keeps the unverified reason and location together', () => {
    expect(unverifiedLines({ reason: 'r' }, { cell: 1, line: 5 })[0]).toBe('⚠️ Compiled, but not verified: r (code cell 1, line 5)')
  })
})
