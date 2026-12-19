import { describe, expect, it } from 'vitest'
import { renderHook } from '@testing-library/react'
import { useUnsavedWorkGuard } from './useUnsavedWorkGuard'

const fire = () => {
  const event = new Event('beforeunload', { cancelable: true })
  window.dispatchEvent(event)
  return event.defaultPrevented
}

describe('useUnsavedWorkGuard', () => {
  it('asks for confirmation only while active', () => {
    const { rerender, unmount } = renderHook(({ on }) => useUnsavedWorkGuard(on), { initialProps: { on: false } })
    expect(fire()).toBe(false)
    rerender({ on: true })
    expect(fire()).toBe(true)
    rerender({ on: false })
    expect(fire()).toBe(false)
    rerender({ on: true })
    unmount()
    expect(fire()).toBe(false)
  })
})
