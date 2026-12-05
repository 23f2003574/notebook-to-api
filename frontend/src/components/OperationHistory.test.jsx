import { afterEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import OperationHistory from './OperationHistory'

const reply = (body, status = 200) => ({
  ok: status < 400, status, headers: { get: () => null },
  json: async () => body, text: async () => JSON.stringify(body), clone() { return this },
})
const COMPILES = [
  { compiled_at: '2026-01-01T10:00:00+00:00', notebook_filename: 'old.ipynb', endpoint_count: 1, dependency_count: 2, secret_token: 'LEAK' },
  { compiled_at: '2026-01-02T10:00:00+00:00', notebook_filename: 'new.ipynb', endpoint_count: 3, dependency_count: 1, source_notebook_sha256: 'abcdef0123456789' },
]
const open = () => fireEvent.click(screen.getByRole('button', { name: 'Show compile and deploy history' }))

afterEach(() => vi.unstubAllGlobals())

describe('OperationHistory', () => {
  it('shows a loading state, then newest-first entries without unlisted fields', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply({ entries: COMPILES })))
    render(<OperationHistory />)
    open()
    expect(screen.getByRole('status')).toHaveTextContent('Loading compile history')
    const list = await screen.findByTestId('history-compile')
    const items = list.querySelectorAll('li')
    expect(items).toHaveLength(2)
    expect(items[0]).toHaveTextContent('new.ipynb')
    expect(items[0]).toHaveTextContent('3 endpoints')
    expect(items[0]).toHaveTextContent('sha256 abcdef012345')
    expect(items[1]).toHaveTextContent('Succeeded')
    expect(document.body.textContent).not.toContain('LEAK')
    expect(screen.getByRole('link', { name: 'open the audit trail' })).toHaveAttribute('href', '#governance-audit')
  })

  it('explains an empty history and switches to deployments', async () => {
    const fetchMock = vi.fn(async (url) => reply(String(url).includes('deploy')
      ? { entries: [{ deployed_at: '2026-01-03T10:00:00+00:00', tag: 'app:1', platform: 'linux/amd64', pushed: false, source_notebook_filename: 'n.ipynb' }] }
      : { entries: [] }))
    vi.stubGlobal('fetch', fetchMock)
    render(<OperationHistory />)
    open()
    expect(await screen.findByText(/No compile history yet/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Deployments' }))
    expect(await screen.findByTestId('history-deploy')).toHaveTextContent('image app:1 · platform linux/amd64 · built locally')
  })

  it('reports an API failure', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply({ detail: 'history is unavailable' }, 500)))
    render(<OperationHistory />)
    open()
    expect(await screen.findByRole('alert')).toHaveTextContent('history is unavailable')
  })

  it('lets an admin clear history only after confirming', async () => {
    const calls = []
    let entries = COMPILES
    vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
      calls.push(init.method || 'GET')
      if (init.method === 'DELETE') { entries = []; return reply({ deleted_count: 2 }) }
      return reply({ entries })
    }))
    render(<OperationHistory caller={{ scope: 'admin', can: { clear_history: true } }} />)
    open()
    fireEvent.click(await screen.findByRole('button', { name: 'Clear compile history' }))
    expect(calls).not.toContain('DELETE')
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(calls).not.toContain('DELETE')
    fireEvent.click(screen.getByRole('button', { name: 'Clear compile history' }))
    fireEvent.click(screen.getByRole('button', { name: 'Yes, clear compile history' }))
    await waitFor(() => expect(screen.getByText(/Cleared 2 compile history entries/)).toBeInTheDocument())
    expect(await screen.findByText(/No compile history yet/)).toBeInTheDocument()
  })

  it('keeps history visible but not clearable for a read-scope key', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply({ entries: COMPILES })))
    render(<OperationHistory caller={{ scope: 'read', can: { clear_history: false } }} />)
    open()
    expect(await screen.findByTestId('history-compile')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Clear compile history' })).toBeDisabled()
  })

  it('rolls back to a recorded digest only after confirmation', async () => {
    const digest = 'sha256:' + 'a'.repeat(64)
    const fetchMock = vi.fn(async (url, init) => (init && init.method === 'POST'
      ? reply({ status: 'success' })
      : reply({ entries: [{ deployed_at: '2026-01-03T10:00:00+00:00', tag: 'app:1', pushed: true, image_digest: digest }] })))
    vi.stubGlobal('fetch', fetchMock)
    render(<OperationHistory />)
    open()
    fireEvent.click(await screen.findByRole('button', { name: 'Deployments' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Roll back to this image' }))
    expect(fetchMock.mock.calls.some(([, init]) => init && init.method === 'POST')).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: 'Yes, roll back' }))
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('kubernetes.yaml now deploys'))
    const post = fetchMock.mock.calls.find(([, init]) => init && init.method === 'POST')
    expect(String(post[0])).toMatch(/\/api\/deploy\/rollback$/)
    expect(JSON.parse(post[1].body)).toEqual({ image_digest: digest, confirm: true })
  })

  it('lists archived deployments only when asked and marks them as archived rollback targets', async () => {
    const digest = `sha256:${'b'.repeat(64)}`
    const fetchMock = vi.fn(async (url) => reply(String(url).includes('include_archive=true')
      ? { entries: [{ deployed_at: '2026-01-01T10:00:00+00:00', tag: 'app:old', pushed: true, image_digest: digest, archived: true },
                    { deployed_at: '2026-01-03T10:00:00+00:00', tag: 'app:new', pushed: false, archived: false }] }
      : { entries: [{ deployed_at: '2026-01-03T10:00:00+00:00', tag: 'app:new', pushed: false }] }))
    vi.stubGlobal('fetch', fetchMock)
    render(<OperationHistory />)
    open()
    fireEvent.click(await screen.findByRole('button', { name: 'Deployments' }))
    await screen.findByTestId('history-deploy')
    expect(screen.queryByText('archived')).not.toBeInTheDocument()
    expect(fetchMock.mock.calls.every(([url]) => !String(url).includes('include_archive'))).toBe(true)
    fireEvent.click(screen.getByRole('checkbox', { name: /Include archived deployments/ }))
    expect(await screen.findByText('archived')).toBeInTheDocument()
    expect(String(fetchMock.mock.calls.at(-1)[0])).toMatch(/\/api\/deploy\/history\?limit=25&include_archive=true$/)
    expect(screen.getByTestId('history-deploy')).toHaveTextContent('image app:old')
  })

  it('previews a cluster rollback with a dry run, then rolls back only the chosen allowlisted target', async () => {
    const digest = `sha256:${'c'.repeat(64)}`
    const target = { context: 'prod-ctx', namespace: 'prod', deployment: 'app' }
    const fetchMock = vi.fn(async (url, init) => {
      if (init && init.method === 'POST') {
        return reply(JSON.parse(init.body).cluster.dry_run ? { status: 'dry_run', intended_image: `repo/app@${digest}` } : { status: 'success' })
      }
      if (String(url).endsWith('/api/deploy/rollback/targets')) return reply({ targets: [target], policy_error: null })
      return reply({ entries: [{ deployed_at: '2026-01-03T10:00:00+00:00', tag: 'app:1', pushed: true, image_digest: digest }] })
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<OperationHistory />)
    open()
    fireEvent.click(await screen.findByRole('button', { name: 'Deployments' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Roll back to this image' }))
    const select = await screen.findByRole('combobox', { name: 'Cluster to roll back' })
    expect(screen.queryByRole('button', { name: 'Preview (dry run)' })).toBeNull()
    fireEvent.change(select, { target: { value: '0' } })
    fireEvent.click(screen.getByRole('button', { name: 'Preview (dry run)' }))
    expect(await screen.findByText(/Dry run: prod-ctx\/prod\/app would be set to/)).toBeInTheDocument()
    const posts = () => fetchMock.mock.calls.filter(([, init]) => init && init.method === 'POST')
    expect(JSON.parse(posts()[0][1].body).cluster).toEqual({ context: 'prod-ctx', namespace: 'prod', deployment: 'app', dry_run: true })
    expect(screen.getByRole('alertdialog')).toHaveTextContent('Roll prod-ctx/prod/app back to this image?')
    fireEvent.click(screen.getByRole('button', { name: 'Yes, roll back' }))
    await waitFor(() => expect(posts()).toHaveLength(2))
    expect(JSON.parse(posts()[1][1].body).cluster.dry_run).toBe(false)
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('prod-ctx/prod/app and kubernetes.yaml now deploy'))
  })

  it('loads deployments a page at a time and appends older pages by cursor', async () => {
    const page = (n) => ({ deployed_at: `2026-01-0${n}T10:00:00+00:00`, tag: `app:${n}`, pushed: false })
    const fetchMock = vi.fn(async (url) => reply(String(url).includes('cursor=C1')
      ? { entries: [page(1)], next_cursor: null }
      : { entries: [page(2)], next_cursor: 'C1' }))
    vi.stubGlobal('fetch', fetchMock)
    const historyCalls = () => fetchMock.mock.calls.map(([url]) => String(url)).filter((url) => url.includes('/history'))
    render(<OperationHistory />)
    open()
    fireEvent.click(await screen.findByRole('button', { name: 'Deployments' }))
    await screen.findByText(/image app:2/)
    expect(String(historyCalls().at(-1))).toMatch(/\/api\/deploy\/history\?limit=25$/)
    fireEvent.click(screen.getByRole('button', { name: 'Load older deployments' }))
    await screen.findByText(/image app:1/)
    expect(screen.getByText(/image app:2/)).toBeInTheDocument()
    expect(String(historyCalls().at(-1))).toMatch(/\/api\/deploy\/history\?limit=25&cursor=C1$/)
    expect(screen.queryByRole('button', { name: 'Load older deployments' })).toBeNull()
  })
})
