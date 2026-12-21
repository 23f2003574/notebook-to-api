import { fireEvent, render, screen } from '@testing-library/react'
import { describe, it, expect, vi } from 'vitest'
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

describe('log export', () => {
  it('copies the logs and hides the buttons when empty', async () => {
    const writeText = vi.fn().mockResolvedValue()
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    const { rerender } = render(<CompilationLogs logs={[]} />)
    expect(screen.queryByRole('button', { name: 'Copy logs' })).toBeNull()
    rerender(<CompilationLogs logs={['a', 'b']} />)
    fireEvent.click(screen.getByRole('button', { name: 'Copy logs' }))
    await screen.findByText('Logs copied')
    expect(writeText).toHaveBeenCalledWith('a\nb')
    expect(screen.getByRole('button', { name: 'Download logs' })).toBeInTheDocument()
  })

  it('says so when the browser blocks the clipboard', async () => {
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: vi.fn().mockRejectedValue(new Error('no')) }, configurable: true })
    render(<CompilationLogs logs={['a']} />)
    fireEvent.click(screen.getByRole('button', { name: 'Copy logs' }))
    await screen.findByText(/Could not copy the logs/)
  })
})

describe('CompilationLogs busy state', () => {
  it('marks the log busy while a compile is running so assistive technology waits for the result', () => {
    const { rerender } = render(<CompilationLogs logs={['start']} busy />)
    expect(screen.getByRole('log')).toHaveAttribute('aria-busy', 'true')
    rerender(<CompilationLogs logs={['start', 'done']} busy={false} />)
    expect(screen.getByRole('log')).toHaveAttribute('aria-busy', 'false')
  })
})
