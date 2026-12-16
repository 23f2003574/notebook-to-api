import { render, screen, fireEvent, act } from '@testing-library/react'
import { describe, it, expect, vi, afterEach } from 'vitest'
import EndpointTester from './EndpointTester'

const setup = (fetchImpl) => {
  vi.stubGlobal('fetch', vi.fn(fetchImpl))
  const view = render(<EndpointTester endpoints={['/add']} functions={[]} />)
  fireEvent.change(view.container.querySelector('select'), { target: { value: '/add' } })
  return view
}
const reply = (status, text) => ({ status, ok: status >= 200 && status < 300, text: async () => text })
const hangingFetch = (_url, init) => new Promise((_resolve, reject) => {
  init.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('EndpointTester request handling', () => {
  it('shows the real HTTP status and raw text for a non-JSON reply', async () => {
    const view = setup(async () => reply(502, '<html>Bad Gateway</html>'))
    fireEvent.click(screen.getByText('Send Request'))
    expect(await screen.findByText('HTTP 502')).toBeInTheDocument()
    expect(view.container.textContent).toContain('<html>Bad Gateway</html>')
    expect(view.container.textContent).not.toContain('Unexpected token')
    expect(view.container.textContent).not.toContain('Status unavailable')
  })

  it('still parses a JSON reply', async () => {
    setup(async () => reply(200, '{"result": 4}'))
    fireEvent.click(screen.getByText('Send Request'))
    expect(await screen.findByText('HTTP 200')).toBeInTheDocument()
  })

  it('times out a request that never answers and becomes actionable again', async () => {
    vi.useFakeTimers()
    const view = setup(hangingFetch)
    fireEvent.click(screen.getByText('Send Request'))
    expect(screen.getByText('Sending...')).toBeDisabled()
    await act(async () => { await vi.advanceTimersByTimeAsync(30001) })
    expect(view.container.textContent).toContain('timed out after 30 seconds')
    expect(screen.getByText('Send Request')).not.toBeDisabled()
  })

  it('cancels an in-flight request with the Cancel button', async () => {
    const view = setup(hangingFetch)
    fireEvent.click(screen.getByText('Send Request'))
    fireEvent.click(await screen.findByText('Cancel'))
    expect(await screen.findByText('Send Request')).not.toBeDisabled()
    expect(view.container.textContent).toContain('The request was cancelled')
    expect(screen.queryByText('Cancel')).toBeNull()
  })

  it('refreshing a task with a non-JSON reply shows the status and text', async () => {
    let calls = 0
    const view = setup(async () => (++calls === 1
      ? reply(202, '{"task_id": "t1", "status": "processing"}')
      : reply(503, 'upstream down')))
    fireEvent.click(screen.getByText('Send Request'))
    fireEvent.click(await screen.findByText(/Refresh task status/))
    expect(await screen.findByText('HTTP 503')).toBeInTheDocument()
    expect(view.container.textContent).toContain('upstream down')
  })
})

describe('EndpointTester response size', () => {
  it('reports the size of the reply in bytes, not characters', async () => {
    const body = '{"result": "héllo ✓"}'
    const view = setup(async () => reply(200, body))
    fireEvent.click(screen.getByText('Send Request'))
    await screen.findByText('HTTP 200')
    const bytes = new TextEncoder().encode(body).length
    expect(bytes).toBeGreaterThan(body.length)
    expect(view.container.textContent).toContain(`Response Size: ${bytes} bytes`)
  })
})
