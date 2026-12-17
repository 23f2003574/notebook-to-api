import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { describe, it, expect, vi, afterEach } from 'vitest'
import NotebookLibrary from './NotebookLibrary'

const reply = (body, status = 200) => ({ ok: status < 300, status, headers: { get: () => null }, json: async () => body, text: async () => JSON.stringify(body) })
const nb = (filename, tags = []) => ({ filename, size_bytes: 10, tags })

afterEach(() => vi.unstubAllGlobals())

describe('NotebookLibrary list states', () => {
  it('keeps the tag filter usable when a filter matches no notebook', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url) => {
      const u = String(url)
      if (u.includes('tag=gone')) return reply({ notebooks: [], trash_count: 0 })
      return reply({ notebooks: [nb('a.ipynb', ['gone'])], trash_count: 0 })
    }))
    render(<NotebookLibrary onOpen={() => {}} refreshKey="x" />)
    await screen.findByText('a.ipynb')
    fireEvent.change(screen.getByLabelText('Filter by tag'), { target: { value: 'gone' } })
    expect(await screen.findByTestId('no-tag-match')).toBeInTheDocument()
    expect(screen.getByLabelText('Filter by tag')).toBeInTheDocument()
    fireEvent.click(screen.getByText('Show all notebooks'))
    expect(await screen.findByText('a.ipynb')).toBeInTheDocument()
  })

  it('still offers the trash after the last notebook was deleted', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url) => {
      if (String(url).includes('/trash')) return reply({ items: [{ trash_id: 't1', filename: 'a.ipynb', expires_at: '2030-01-01T00:00:00Z' }] })
      return reply({ notebooks: [], trash_count: 1 })
    }))
    render(<NotebookLibrary onOpen={() => {}} refreshKey="x" />)
    fireEvent.click(await screen.findByText('Trash (1)'))
    expect(await screen.findByLabelText('Restore a.ipynb from the trash')).toBeInTheDocument()
    expect(screen.getByText('No notebooks uploaded yet')).toBeInTheDocument()
  })

  it('retries a failed list load', async () => {
    let calls = 0
    vi.stubGlobal('fetch', vi.fn(async () => (++calls === 1 ? reply({ detail: 'down' }, 500) : reply({ notebooks: [nb('a.ipynb')], trash_count: 0 }))))
    render(<NotebookLibrary onOpen={() => {}} refreshKey="x" />)
    fireEvent.click(await screen.findByText('Retry'))
    expect(await screen.findByText('a.ipynb')).toBeInTheDocument()
  })

  it('narrows the list by file name', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply({ notebooks: [nb('sales.ipynb'), nb('Churn.ipynb')], trash_count: 0 })))
    render(<NotebookLibrary onOpen={() => {}} refreshKey="x" />)
    await screen.findByText('sales.ipynb')
    fireEvent.change(screen.getByLabelText('Search notebooks'), { target: { value: 'CHURN' } })
    expect(screen.queryByText('sales.ipynb')).not.toBeInTheDocument()
    expect(screen.getByText('Churn.ipynb')).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Search notebooks'), { target: { value: 'zzz' } })
    expect(screen.getByTestId('no-name-match')).toBeInTheDocument()
  })
})
