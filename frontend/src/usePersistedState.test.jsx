import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { usePersistedState } from './usePersistedState'

beforeEach(() => window.sessionStorage.clear())

describe('usePersistedState', () => {
  it('restores the value after a remount', () => {
    const first = renderHook(() => usePersistedState('k', ''))
    act(() => first.result.current[1]('abc'))
    first.unmount()
    expect(renderHook(() => usePersistedState('k', '')).result.current[0]).toBe('abc')
  })

  it('falls back to the initial value for corrupt or blocked storage', () => {
    window.sessionStorage.setItem('k', '{bad')
    expect(renderHook(() => usePersistedState('k', 'x')).result.current[0]).toBe('x')
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new Error('blocked') })
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('blocked') })
    const { result } = renderHook(() => usePersistedState('k2', 'y'))
    expect(result.current[0]).toBe('y')
    act(() => result.current[1]('z'))
    expect(result.current[0]).toBe('z')
    vi.restoreAllMocks()
  })
})
