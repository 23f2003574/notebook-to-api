import { afterEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import Dashboard from './Dashboard'

const reply = (body, status = 200) => ({
  ok: status < 400, status, json: async () => body, text: async () => JSON.stringify(body), headers: { get: () => null },
  clone() { return reply(body, status) }
})
const DETAIL = 'RuntimeError: boom at notebook_module.py:9 in <module> (code cell 3, line 2: `raise RuntimeError("boom")`)'
afterEach(() => vi.unstubAllGlobals())

const openWith = async (compile) => {
  const sent = []
  vi.stubGlobal('fetch', vi.fn(async (url, options = {}) => {
    const path = String(url)
    if (path.includes('/api/compile')) {
      sent.push(JSON.parse(options.body))
      return compile(sent.at(-1))
    }
    if (path.includes('/api/upload')) return reply({ status: 'success', filename: 'v.ipynb', path: 'v.ipynb' })
    if (path.includes('/api/health')) return reply({ status: 'healthy' })
    return reply({ notebooks: [], functions: [], endpoints: [], records: [] })
  }))
  const { container } = render(<Dashboard />)
  const file = new File(['{}'], 'v.ipynb', { type: 'application/json' })
  fireEvent.change(container.querySelector('input[type="file"]'), { target: { files: [file] } })
  await waitFor(() => expect(screen.getByRole('button', { name: /compile now/i })).toBeEnabled())
  return sent
}
const compileNow = () => fireEvent.click(screen.getByRole('button', { name: /compile now/i }))

describe('a notebook that fails on import', () => {
  it('shows the failing cell and compiles anyway only when that is ticked', async () => {
    const sent = await openWith((body) => body.allow_import_errors
      ? reply({ status: 'success', functions: [], endpoints: [], import_validation: { status: 'failed', reason: DETAIL }, message: 'Notebook compiled anyway, but its endpoints will fail: ' + DETAIL })
      : reply({ status: 'failure', error: 'notebook_import_failed', detail: DETAIL }, 422))
    compileNow()
    expect(await screen.findByText(/Compilation failed:.*code cell 3, line 2/)).toBeInTheDocument()
    expect(sent[0]).not.toHaveProperty('allow_import_errors')

    const option = screen.getByRole('checkbox', { name: /compile anyway/i })
    expect(option).not.toBeChecked()
    fireEvent.click(option)
    await waitFor(() => expect(screen.getByRole('button', { name: /compile now/i })).toBeEnabled())
    compileNow()
    expect(await screen.findByText(/compiled anyway, but its endpoints will fail:.*code cell 3, line 2/)).toBeInTheDocument()
    expect(sent[1].allow_import_errors).toBe(true)
    expect(screen.queryByText(/Compilation successful/)).not.toBeInTheDocument()
  })
})

describe('compile refusals keep their evidence', () => {
  it('shows the notebook location and what to do when the import check refuses the notebook', async () => {
    await openWith(() => reply({
      status: 'failure', error: 'notebook_import_failed', detail: 'PermissionError: denied',
      failure_location: { cell: 2, line: 4, source: "os.makedirs('d')" }
    }, 422))
    compileNow()
    expect(await screen.findByText(/At code cell 2, line 4: os.makedirs/)).toBeInTheDocument()
    expect(screen.getByText(/cannot be imported, so every endpoint would fail/)).toBeInTheDocument()
    expect(screen.queryByText(/Compilation successful/)).not.toBeInTheDocument()
  })

  it('says an unavailable check is not a success', async () => {
    await openWith(() => reply({ status: 'failure', error: 'import_validation_unavailable', detail: 'could not be checked' }, 422))
    compileNow()
    expect(await screen.findByText(/nothing is known about it and it was not accepted/)).toBeInTheDocument()
  })

  it('names the cell when the import could not be verified here', async () => {
    await openWith(() => reply({
      status: 'success', functions: [], endpoints: [], import_validation: { status: 'unverified', reason: "library 'x' missing" },
      failure_location: { cell: 1, line: 1, source: 'import x' }
    }))
    compileNow()
    expect(await screen.findByText(/not verified: library 'x' missing \(code cell 1, line 1: import x\)/)).toBeInTheDocument()
  })
})
