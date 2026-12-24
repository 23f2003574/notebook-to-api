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
