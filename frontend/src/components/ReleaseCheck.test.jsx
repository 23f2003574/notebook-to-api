import { afterEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import ReleaseCheck from './ReleaseCheck'
import { isFinished, refusalMessage, statusTone } from '../releaseChecks'

const reply = (body, status = 200) => ({ ok: status < 300, status, json: async () => body, headers: { get: () => null } })
const task = (over = {}) => ({ task_id: 't1', status: 'running', kind: 'notebook', notebooks: ['n.ipynb'], live: true,
  verdict: null, stages: [], error: null, started_at: 1, finished_at: null, ...over })
afterEach(() => vi.unstubAllGlobals())
// Answers the panel's history request (GET /api/release-checks?...) with `checks`, and everything else with `inner`.
const withList = (inner, checks = []) => vi.fn(async (url, init) => (
  /\/api\/release-checks\?/.test(String(url)) ? reply({ checks }) : inner(url, init)))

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
    vi.stubGlobal('fetch', withList(fetch))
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
    vi.stubGlobal('fetch', withList(fetch))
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
    vi.stubGlobal('fetch', withList(fetch))
    render(<ReleaseCheck notebook="n.ipynb" pollMs={10} />)
    fireEvent.click(screen.getByTestId('release-check-start'))
    await waitFor(() => expect(screen.getByTestId('release-check-cancel')).toBeInTheDocument())
    fireEvent.click(screen.getByTestId('release-check-cancel'))
    await waitFor(() => expect(screen.getByTestId('release-check-status')).toHaveTextContent('cancelled'))
    expect(fetch.mock.calls.find(([, i]) => i?.method === 'DELETE')[0]).toContain('/api/release-checks/t1')
  })

  it('explains a refusal instead of showing a broken panel', async () => {
    vi.stubGlobal('fetch', withList(vi.fn(async () => reply({ detail: '2 release check(s) are already running; try again later.' }, 429))))
    render(<ReleaseCheck notebook="n.ipynb" />)
    fireEvent.click(screen.getByTestId('release-check-start'))
    await waitFor(() => expect(screen.getByTestId('release-check-error')).toHaveTextContent('already running'))
    expect(screen.queryByTestId('release-check-status')).not.toBeInTheDocument()
  })

  it('shows why a check ended without a verdict', async () => {
    vi.stubGlobal('fetch', withList(vi.fn(async () => reply(task({ status: 'interrupted', finished_at: 2,
      error: 'the dashboard stopped while this check ran; start it again' }), 202))))
    render(<ReleaseCheck notebook="n.ipynb" />)
    fireEvent.click(screen.getByTestId('release-check-start'))
    await waitFor(() => expect(screen.getByTestId('release-check-task-error')).toHaveTextContent('dashboard stopped'))
  })
})

describe('ReleaseCheck after a reload', () => {
  it('resumes the latest running check and lists the earlier ones', async () => {
    const running = task({ task_id: 'new', started_at: 1700000100 })
    const older = task({ task_id: 'old', status: 'failed', verdict: 'failed', started_at: 1700000000, finished_at: 1700000050 })
    const polls = vi.fn(async () => reply(task({ task_id: 'new', status: 'passed', verdict: 'passed', finished_at: 1700000200,
      stages: [{ stage: 'compile', status: 'passed', message: null }] })))
    const fetch = withList(polls, [running, older])
    vi.stubGlobal('fetch', fetch)
    render(<ReleaseCheck notebook="n b.ipynb" pollMs={10} />)
    await waitFor(() => expect(screen.getByTestId('release-check-status')).toHaveTextContent('passed'))
    expect(String(fetch.mock.calls[0][0])).toContain('/api/release-checks?limit=6&notebook=n+b.ipynb')
    expect(String(polls.mock.calls[0][0])).toContain('/api/release-checks/new')
    const items = screen.getAllByTestId('release-check-history-item')
    expect(items.map((i) => i.getAttribute('data-status'))).toEqual(['failed'])
    expect(screen.getByTestId('release-check-announce')).toHaveTextContent('Release check passed')
    expect(screen.getByTestId('release-check-announce')).toHaveAttribute('aria-live', 'polite')
  })

  it('shows a finished latest check without polling it', async () => {
    const done = task({ task_id: 'd', status: 'passed', verdict: 'passed', finished_at: 5 })
    const polls = vi.fn()
    vi.stubGlobal('fetch', withList(polls, [done]))
    render(<ReleaseCheck notebook="n.ipynb" pollMs={10} />)
    await waitFor(() => expect(screen.getByTestId('release-check-status')).toHaveTextContent('passed'))
    await new Promise((r) => setTimeout(r, 40))
    expect(polls).not.toHaveBeenCalled()
    expect(screen.queryByTestId('release-check-history')).not.toBeInTheDocument()
  })
})

describe('ReleaseCheck options', () => {
  it('releases several notebooks together as a project, with a reproducibility check', async () => {
    const inner = vi.fn(async (url) => (String(url).endsWith('/api/notebooks')
      ? reply({ notebooks: [{ filename: 'a.ipynb' }, { filename: 'b.ipynb' }, { filename: 'c.ipynb' }] })
      : reply(task({ kind: 'project', status: 'passed', finished_at: 2, notebooks: ['a.ipynb', 'c.ipynb'],
        stages: [{ stage: 'svc_a: compile', status: 'passed', message: null }] }), 202)))
    vi.stubGlobal('fetch', withList(inner))
    render(<ReleaseCheck notebook="a.ipynb" pollMs={10} />)
    fireEvent.click(screen.getByLabelText('Check the build is reproducible'))
    fireEvent.click(screen.getByLabelText('Release with other notebooks (project)'))
    fireEvent.click(await screen.findByLabelText('c.ipynb'))
    expect(screen.queryByLabelText('a.ipynb')).not.toBeInTheDocument()  // the panel's own notebook is always included
    fireEvent.click(screen.getByTestId('release-check-start'))
    await waitFor(() => expect(screen.getByTestId('release-check-status')).toHaveTextContent('passed'))
    const post = inner.mock.calls.find(([, init]) => init?.method === 'POST')
    expect(JSON.parse(post[1].body)).toEqual({ notebooks: ['a.ipynb', 'c.ipynb'], live: true, reproducible: true })
    expect(screen.getByTestId('release-check-stage')).toHaveTextContent('svc_a: compile')
  })

  it('sends a single notebook when no other is chosen', async () => {
    const inner = vi.fn(async () => reply(task({ status: 'passed', finished_at: 2 }), 202))
    vi.stubGlobal('fetch', withList(inner))
    render(<ReleaseCheck notebook="a.ipynb" pollMs={10} />)
    fireEvent.click(screen.getByTestId('release-check-start'))
    await waitFor(() => expect(screen.getByTestId('release-check-status')).toHaveTextContent('passed'))
    expect(JSON.parse(inner.mock.calls[0][1].body)).toEqual({ notebook: 'a.ipynb', live: true })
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
