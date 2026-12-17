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
})
