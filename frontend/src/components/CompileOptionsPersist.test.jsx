import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import Dashboard from './Dashboard'

afterEach(() => { vi.unstubAllGlobals(); window.sessionStorage.clear() })

describe('compile options', () => {
  it('restores the pin options but never the network permission', () => {
    vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})))
    window.sessionStorage.setItem('compile.pinVersions', 'true')
    window.sessionStorage.setItem('compile.requirePinned', 'true')
    window.sessionStorage.setItem('compile.allowNetwork', 'true')
    render(<Dashboard />)
    const boxes = screen.getAllByRole('checkbox')
    expect(boxes.filter((b) => b.checked)).toHaveLength(2)
  })
})
