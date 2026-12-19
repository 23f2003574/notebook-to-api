import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import Dashboard from './Dashboard'

afterEach(() => vi.unstubAllGlobals())

describe('Dashboard landmarks', () => {
  it('has a main landmark and a skip link that targets it', () => {
    vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})))
    render(<Dashboard />)
    const main = screen.getByRole('main')
    const skip = screen.getByRole('link', { name: 'Skip to main content' })
    expect(skip).toHaveAttribute('href', `#${main.id}`)
    expect(main).toHaveAttribute('tabindex', '-1')
  })
})
