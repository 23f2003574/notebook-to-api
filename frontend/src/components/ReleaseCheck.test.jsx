import { afterEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import ReleaseCheck from './ReleaseCheck'
import { isFinished, refusalMessage, statusTone } from '../releaseChecks'

const reply = (body, status = 200) => ({ ok: status < 300, status, json: async () => body, headers: { get: () => null } })
const task = (over = {}) => ({ task_id: 't1', status: 'running', kind: 'notebook', notebooks: ['n.ipynb'], live: true,
  verdict: null, stages: [], error: null, started_at: 1, finished_at: null, ...over })
afterEach(() => vi.unstubAllGlobals())

describe('ReleaseCheck', () => {
  it('starts a check for the notebook, shows stages as they finish and the verdict', async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(reply(task(), 202))
      .mockResolvedValueOnce(reply(task({ stages: [{ stage: 'compile', status: 'passed', message: null }] })))
      .mockResolvedValue(reply(task({ status: 'failed', verdict: 'failed', finished_at: 2, stages: [
        { stage: 'compile', status: 'passed', message: null },
        { stage: 'live_contract', status: 'failed', message: 'POST /f: 200 body breaks the documented schema' },
        { stage: 'sdk_typescript', status: 'not_run', message: 'node is not installed' },
      ] })))
    vi.stubGlobal('fetch', fetch)
    render(<ReleaseCheck notebook="my nb.ipynb" pollMs={10} />)
    fireEvent.click(screen.getByTestId('release-check-start'))
    await waitFor(() => expect(screen.getByTestId('release-check-status')).toHaveTextContent('failed'))
    const [url, init] = fetch.mock.calls[0]
    expect(String(url)).toContain('/api/release-checks')
    expect(init.method).toBe('POST')
    expect(JSON.parse(init.body)).toEqual({ notebook: 'my nb.ipynb', live: true })
    expect(String(fetch.mock.calls[1][0])).toContain('/api/release-checks/t1')
    const stages = screen.getAllByTestId('release-check-stage')
    expect(stages.map((s) => s.getAttribute('data-status'))).toEqual(['passed', 'failed', 'not_run'])
    expect(stages[1]).toHaveTextContent('breaks the documented schema')
    expect(screen.getByTestId('release-check-start')).toHaveTextContent('Run again')
    const calls = fetch.mock.calls.length
    await new Promise((r) => setTimeout(r, 50))
    expect(fetch.mock.calls.length).toBe(calls)  // a finished check is not polled any more
  })

  it('sends live: false when the live checks are switched off', async () => {
    const fetch = vi.fn().mockResolvedValue(reply(task({ status: 'passed', finished_at: 2 }), 202))
    vi.stubGlobal('fetch', fetch)
    render(<ReleaseCheck notebook="n.ipynb" pollMs={10} />)
    fireEvent.click(screen.getByLabelText('Run the compiled app (live checks)'))
    fireEvent.click(screen.getByTestId('release-check-start'))
    await waitFor(() => expect(screen.getByTestId('release-check-status')).toHaveTextContent('passed'))
    expect(JSON.parse(fetch.mock.calls[0][1].body).live).toBe(false)
  })

  it('cancels a running check', async () => {
    const fetch = vi.fn(async (url, init = {}) => {
      if (init.method === 'POST') return reply(task(), 202)
      if (init.method === 'DELETE') return reply(task({ status: 'cancelling' }))
      return reply(task({ status: fetch.mock.calls.some(([, i]) => i?.method === 'DELETE') ? 'cancelled' : 'running',
        finished_at: null }))
    })
    vi.stubGlobal('fetch', fetch)
    render(<ReleaseCheck notebook="n.ipynb" pollMs={10} />)
    fireEvent.click(screen.getByTestId('release-check-start'))
    await waitFor(() => expect(screen.getByTestId('release-check-cancel')).toBeInTheDocument())
    fireEvent.click(screen.getByTestId('release-check-cancel'))
    await waitFor(() => expect(screen.getByTestId('release-check-status')).toHaveTextContent('cancelled'))
    expect(fetch.mock.calls.find(([, i]) => i?.method === 'DELETE')[0]).toContain('/api/release-checks/t1')
  })

  it('explains a refusal instead of showing a broken panel', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply({ detail: '2 release check(s) are already running; try again later.' }, 429)))
    render(<ReleaseCheck notebook="n.ipynb" />)
    fireEvent.click(screen.getByTestId('release-check-start'))
    await waitFor(() => expect(screen.getByTestId('release-check-error')).toHaveTextContent('already running'))
    expect(screen.queryByTestId('release-check-status')).not.toBeInTheDocument()
  })

  it('shows why a check ended without a verdict', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply(task({ status: 'interrupted', finished_at: 2,
      error: 'the dashboard stopped while this check ran; start it again' }), 202)))
    render(<ReleaseCheck notebook="n.ipynb" />)
    fireEvent.click(screen.getByTestId('release-check-start'))
    await waitFor(() => expect(screen.getByTestId('release-check-task-error')).toHaveTextContent('dashboard stopped'))
  })
})

describe('release check helpers', () => {
  it('knows which statuses are final and how to show them', () => {
    expect(['passed', 'failed', 'cancelled', 'error', 'interrupted'].every(isFinished)).toBe(true)
    expect(isFinished('running') || isFinished('cancelling')).toBe(false)
    expect(statusTone('not_run')).toBe('skipped')
    expect(refusalMessage(403)).toContain('admin key')
    expect(refusalMessage(503)).toContain('compile slots')
  })
})
