import { render, screen, fireEvent } from '@testing-library/react'
import { describe, it, expect, vi, afterEach } from 'vitest'
import EndpointTester from './EndpointTester'

const fn = { name: 'add', args: [{ name: 'a', type: 'int' }, { name: 'tag', type: 'str', default: 'x' }, { name: 'xs', type: 'list[int]' }, { name: 'o' }] }
const reply = (status, text) => ({ status, ok: status < 300, text: async () => text })
const mount = (functions = [fn], endpoints = ['/add', '/sub']) => {
  const view = render(<EndpointTester endpoints={endpoints} functions={functions} />)
  const select = view.container.querySelector('select')
  return { view, pick: (v) => fireEvent.change(select, { target: { value: v } }) }
}
const body = (view) => JSON.parse(view.container.querySelector('textarea').value)

afterEach(() => vi.unstubAllGlobals())

describe('EndpointTester ergonomics', () => {
  it('prefills the body from the parameters when no example is recorded', () => {
    const { view, pick } = mount()
    pick('/add')
    expect(body(view)).toEqual({ a: 0, tag: 'x', xs: [], o: null })
  })

  it('says so when the browser blocks copying', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply(200, '{"r":1}')))
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: vi.fn(async () => { throw new Error('denied') }) } })
    const { pick } = mount()
    pick('/add')
    fireEvent.click(screen.getByText('Send Request'))
    fireEvent.click(await screen.findByText('📋 Copy Response'))
    expect(await screen.findByText(/Could not copy the response/)).toBeInTheDocument()
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: vi.fn(async () => {}) } })
    fireEvent.click(screen.getByText('📋 Copy Response'))
    expect(await screen.findByText('Copied the response.')).toBeInTheDocument()
  })

  it('records each request\'s outcome in the history, failures included', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(reply(500, '{"detail":"boom"}'))
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
    vi.stubGlobal('fetch', fetchMock)
    const { pick } = mount()
    pick('/add')
    fireEvent.click(screen.getByText('Send Request'))
    await screen.findByText(/HTTP 500 ·/)
    fireEvent.click(screen.getByText('Send Request'))
    expect(await screen.findByText(/no response ·/)).toBeInTheDocument()
  })

  it('sends the request with Ctrl+Enter from the body box, once', async () => {
    const fetchMock = vi.fn(async () => reply(200, '{"r":1}'))
    vi.stubGlobal('fetch', fetchMock)
    const { view, pick } = mount()
    pick('/add')
    const box = view.container.querySelector('textarea')
    fireEvent.keyDown(box, { key: 'Enter' })
    expect(fetchMock).not.toHaveBeenCalled()
    fireEvent.keyDown(box, { key: 'Enter', ctrlKey: true })
    fireEvent.keyDown(box, { key: 'Enter', ctrlKey: true })
    expect(await screen.findByText('HTTP 200')).toBeInTheDocument()
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('labels its controls and keeps the chosen endpoint selectable while searching', () => {
    mount()
    const select = screen.getByLabelText('Select Endpoint')
    fireEvent.change(select, { target: { value: '/add' } })
    fireEvent.change(screen.getByLabelText(/Search Endpoint/), { target: { value: 'sub' } })
    expect(select.value).toBe('/add')
    expect(screen.getByLabelText('Request Body')).toBeInTheDocument()
  })

  it('Clear also drops the previous 401 notice, search and function details', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => reply(401, '{"detail":"no"}')))
    const { pick } = mount()
    pick('/add')
    fireEvent.click(screen.getByText('Send Request'))
    await screen.findByText(/Authentication required/)
    fireEvent.click(screen.getByText('🗑 Clear'))
    pick('/add')
    expect(screen.queryByText(/Authentication required/)).not.toBeInTheDocument()
    expect(screen.queryByText('HTTP 401')).not.toBeInTheDocument()
  })
})
