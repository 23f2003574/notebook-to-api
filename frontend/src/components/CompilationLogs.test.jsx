import { render, screen } from '@testing-library/react'
import { describe, it, expect } from 'vitest'
import CompilationLogs from './CompilationLogs'

describe('CompilationLogs', () => {
  it('is a labelled, focusable live log that scrolls to the newest line', () => {
    const { rerender } = render(<CompilationLogs logs={['one']} />)
    const log = screen.getByRole('log', { name: 'Compilation logs' })
    expect(log).toHaveAttribute('tabindex', '0')
    Object.defineProperty(log, 'scrollHeight', { configurable: true, value: 500 })
    rerender(<CompilationLogs logs={['one', 'two']} />)
    expect(log.scrollTop).toBe(500)
  })
})
