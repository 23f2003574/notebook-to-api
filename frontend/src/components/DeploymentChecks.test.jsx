import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import DeploymentChecks from './DeploymentChecks'
import { importSummary } from '../deploymentChecks'

const reply = (body, ok = true) => ({ ok, status: ok ? 200 : 404, json: async () => body, headers: { get: () => null } })
afterEach(() => vi.unstubAllGlobals())

const body = (over = {}) => ({
  status: 'passed',
  validation: [{ stage: 'sandbox_import', status: 'passed', severity: 'info', code: null, notebook: 'n.ipynb', cell: null, line: null, message: null }],
  preflight: { status: 'passed', errors: 0, warnings: 0, findings: [] },
  ...over,
})

describe('DeploymentChecks', () => {
  it('asks for the compiled notebook and shows a passing app', async () => {
    const fetch = vi.fn(async () => reply(body()))
    vi.stubGlobal('fetch', fetch)
    render(<DeploymentChecks notebook="my nb.ipynb" refreshKey="a" />)
    await waitFor(() => expect(screen.getByTestId('deployment-checks-status')).toHaveTextContent('passed'))
    expect(String(fetch.mock.calls[0][0])).toContain('/api/deployment-checks?notebook=my%20nb.ipynb')
    expect(screen.getByTestId('deployment-checks-import')).toHaveTextContent('Imported inside the sandbox')
  })

  it('names the failing cell and lists preflight errors', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply(body({
      status: 'failed',
      validation: [{ stage: 'sandbox_import', status: 'failed', cell: 2, line: 4, message: 'ZeroDivisionError' }],
      preflight: { status: 'failed', errors: 1, warnings: 0, findings: [{ severity: 'error', code: 'missing-file', file: 'Dockerfile', message: 'Dockerfile is missing' }] },
    }))))
    render(<DeploymentChecks notebook="n.ipynb" refreshKey="a" />)
    await waitFor(() => expect(screen.getByTestId('deployment-checks-status')).toHaveTextContent('failed'))
    expect(screen.getByTestId('deployment-checks-import')).toHaveTextContent('code cell 2, line 4')
    expect(screen.getByTestId('deployment-checks-errors')).toHaveTextContent('Dockerfile: Dockerfile is missing')
  })

  it('says so when the checks cannot be fetched', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply({ detail: 'none' }, false)))
    render(<DeploymentChecks notebook="n.ipynb" refreshKey="a" />)
    await waitFor(() => expect(screen.getByTestId('deployment-checks-error')).toBeInTheDocument())
  })

  it('treats a reply without the documented shape as unavailable', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply({ status: 'healthy' })))
    render(<DeploymentChecks notebook="n.ipynb" refreshKey="a" />)
    await waitFor(() => expect(screen.getByTestId('deployment-checks-error')).toBeInTheDocument())
  })

  it('never calls a skipped import verified', () => {
    expect(importSummary([{ stage: 'sandbox_import', status: 'not_run', message: 'skipped' }]).tone).toBe('warnings')
    expect(importSummary([]).label).toBe('No validation recorded')
  })
})

describe('DeploymentChecks project checks', () => {
  const project = {
    status: 'failed',
    checks: [
      { check: 'compiled-app', status: 'pass', message: 'app.py is present' },
      { check: 'api-contract', status: 'fail', message: 'POST /f: request schema differs' },
      { check: 'dependency-lock', status: 'warn', message: 'requirements.txt is not hash-locked' },
      { check: 'sdk', status: 'skip', message: 'no generated client' },
      { check: 'runtime-config', status: 'warn', message: 'NOTEBOOK_API_KEY is not set' },
      { check: 'tool:docker', status: 'skip', message: 'docker not found' },
    ],
    host_only_checks: ['runtime-config', 'tool:docker'],
  }

  it('lists every project check, failures first, with the reason of each that did not pass', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply(body({ status: 'failed', project }))))
    render(<DeploymentChecks notebook="n.ipynb" refreshKey="a" />)
    await waitFor(() => expect(screen.getByTestId('deployment-checks-project')).toBeInTheDocument())
    const rows = screen.getAllByTestId('deployment-check')
    expect(rows.map((r) => r.getAttribute('data-status'))).toEqual(['fail', 'warn', 'pass', 'skip'])
    expect(rows[0]).toHaveTextContent('api-contract')
    expect(rows[0]).toHaveTextContent('POST /f: request schema differs')
    expect(rows[2]).not.toHaveTextContent('app.py is present')
    expect(screen.getByTestId('deployment-checks-project-summary')).toHaveTextContent('1 failed, 1 warning(s), 1 passed, 1 skipped')
  })

  it('keeps checks about the dashboard host apart from the verdict', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply(body({ project }))))
    render(<DeploymentChecks notebook="n.ipynb" refreshKey="a" />)
    await waitFor(() => expect(screen.getByTestId('deployment-checks-host')).toBeInTheDocument())
    expect(screen.getByTestId('deployment-checks-host')).toHaveTextContent('NOTEBOOK_API_KEY is not set')
    expect(screen.getAllByTestId('deployment-check').map((r) => r.textContent).join(' ')).not.toContain('runtime-config')
  })

  it('shows a kept answer and re-runs the checks on request', async () => {
    const fetch = vi.fn(async () => reply(body({ project, cached: true })))
    vi.stubGlobal('fetch', fetch)
    render(<DeploymentChecks notebook="n.ipynb" refreshKey="a" />)
    await waitFor(() => expect(screen.getByTestId('deployment-checks-cached')).toBeInTheDocument())
    screen.getByTestId('deployment-checks-rerun').click()
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2))
    expect(String(fetch.mock.calls[1][0])).toContain('refresh=true')
  })

  it('says when a re-run is not allowed and keeps the earlier answer', async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(reply(body({ project })))
      .mockResolvedValueOnce({ ok: false, status: 403, json: async () => ({}), headers: { get: () => null } })
    vi.stubGlobal('fetch', fetch)
    render(<DeploymentChecks notebook="n.ipynb" refreshKey="a" />)
    await waitFor(() => expect(screen.getByTestId('deployment-checks-project')).toBeInTheDocument())
    screen.getByTestId('deployment-checks-rerun').click()
    await waitFor(() => expect(screen.getByTestId('deployment-checks-rerun-note')).toHaveTextContent('compile key'))
    expect(screen.getByTestId('deployment-checks-project')).toBeInTheDocument()
  })

  it('renders an older reply without project checks as before', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply(body())))
    render(<DeploymentChecks notebook="n.ipynb" refreshKey="a" />)
    await waitFor(() => expect(screen.getByTestId('deployment-checks-status')).toBeInTheDocument())
    expect(screen.queryByTestId('deployment-checks-project')).not.toBeInTheDocument()
  })
})
