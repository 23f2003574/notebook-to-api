import { describe, expect, it } from 'vitest'
import { renderHook } from '@testing-library/react'
import { usePageTitle } from './usePageTitle'

describe('usePageTitle', () => {
  it('reflects compiling and backend availability, and resets on unmount', () => {
    const { rerender, unmount } = renderHook((p) => usePageTitle(p), { initialProps: { compiling: false, backendStatus: 'running' } })
    expect(document.title).toBe('Notebook-to-API dashboard')
    rerender({ compiling: true, backendStatus: 'running' })
    expect(document.title).toBe('Compiling… · Notebook-to-API dashboard')
    rerender({ compiling: false, backendStatus: 'unavailable' })
    expect(document.title).toBe('Backend unavailable · Notebook-to-API dashboard')
    unmount()
    expect(document.title).toBe('Notebook-to-API dashboard')
  })
})
