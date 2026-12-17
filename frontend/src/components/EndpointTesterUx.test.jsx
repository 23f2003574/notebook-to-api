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
})
