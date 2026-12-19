import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { useElapsedSeconds } from './useElapsedSeconds'

afterEach(() => vi.useRealTimers())

describe('useElapsedSeconds', () => {
  it('counts while active and resets when stopped', () => {
    vi.useFakeTimers()
    const { result, rerender } = renderHook(({ on }) => useElapsedSeconds(on), { initialProps: { on: true } })
    expect(result.current).toBe(0)
    act(() => { vi.advanceTimersByTime(3000) })
    expect(result.current).toBe(3)
    rerender({ on: false })
    expect(result.current).toBe(0)
  })
})
