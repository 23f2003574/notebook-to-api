import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import LiquidHeader from './LiquidHeader'
import { createLiquidReveal } from '../liquidReveal'

vi.mock('../liquidReveal', () => ({ createLiquidReveal: vi.fn() }))
const reveal = { move: vi.fn(), leave: vi.fn(), resize: vi.fn(), destroy: vi.fn() }
const reducedMotion = (matches) => vi.stubGlobal('matchMedia', vi.fn(() => ({ matches, addEventListener: vi.fn(), removeEventListener: vi.fn() })))
const canvas = () => screen.getByTestId('liquid-reveal')

beforeEach(() => {
  vi.stubGlobal('WebGL2RenderingContext', class {})
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  reducedMotion(false)
  createLiquidReveal.mockReturnValue(reveal)
})
afterEach(() => {
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

describe('LiquidHeader', () => {
  it('follows the pointer in header coordinates and stops when it is removed', () => {
    const { unmount } = render(<LiquidHeader><h1>Title</h1></LiquidHeader>)
    const header = screen.getByRole('banner')
    header.getBoundingClientRect = () => ({ left: 0, top: 0, width: 200, height: 100 })
    fireEvent(header, new MouseEvent('pointermove', { clientX: 50, clientY: 25 }))
    expect(reveal.move).toHaveBeenCalledWith(0.25, 0.25)
    expect(canvas()).toHaveAttribute('data-active', 'true')
    expect(canvas()).toHaveAttribute('aria-hidden', 'true')
    unmount()
    expect(reveal.destroy).toHaveBeenCalledOnce()
  })

  it('is a plain header when the system asks for less motion', () => {
    reducedMotion(true)
    render(<LiquidHeader><h1>Title</h1></LiquidHeader>)
    expect(createLiquidReveal).not.toHaveBeenCalled()
    expect(canvas()).toHaveAttribute('data-active', 'false')
    expect(screen.getByRole('heading', { name: 'Title' })).toBeInTheDocument()
  })

  it('is a plain header without WebGL2, or when the effect cannot start', () => {
    createLiquidReveal.mockReturnValue(null)
    const { unmount } = render(<LiquidHeader><h1>Title</h1></LiquidHeader>)
    expect(canvas()).toHaveAttribute('data-active', 'false')
    unmount()
    vi.stubGlobal('WebGL2RenderingContext', undefined)
    render(<LiquidHeader><h1>Title</h1></LiquidHeader>)
    expect(createLiquidReveal).toHaveBeenCalledOnce()
  })
})
