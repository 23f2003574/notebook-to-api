import { afterEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import NotebookLibrary from './NotebookLibrary'

const reply = (body) => ({ ok: true, status: 200, headers: { get: () => null }, json: async () => body, text: async () => JSON.stringify(body) })
const nb = (filename) => ({ filename, size_bytes: 1, tags: [], description: '', per_notebook_app: null })

afterEach(() => { vi.unstubAllGlobals(); window.sessionStorage.clear() })

describe('notebook search shortcut', () => {
  it('"/" focuses the search unless the user is typing in another field', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply({ notebooks: [nb('a.ipynb'), nb('b.ipynb')], trash_count: 0 })))
    render(<div><input aria-label="other" /><NotebookLibrary onOpen={() => {}} refreshKey="x" /></div>)
    const search = await screen.findByLabelText('Search notebooks')
    expect(search).toHaveAttribute('aria-keyshortcuts', '/')
    fireEvent.keyDown(document.body, { key: '/' })
    expect(search).toHaveFocus()
    search.blur()
    const other = screen.getByLabelText('other')
    other.focus()
    fireEvent.keyDown(other, { key: '/' })
    expect(other).toHaveFocus()
  })
})
