import { fireEvent, render, screen } from '@testing-library/react'
import { describe, it, expect } from 'vitest'
import FunctionList from './FunctionList'

describe('FunctionList', () => {
  it('shows the default value of optional parameters', () => {
    render(<FunctionList functions={[{ name: 'f', args: [{ name: 'a', type: 'int' }, { name: 'tag', type: 'str', default: 'x' }, { name: 'n', default: 0 }] }]} />)
    expect(screen.getByText(/a: int, tag: str = "x", n = 0/)).toBeInTheDocument()
  })
})

describe('FunctionList filter', () => {
  const many = ['alpha', 'beta', 'gamma', 'delta', 'epsilon', 'zeta'].map((name) => ({ name, args: [] }))

  it('filters by name once there are many functions', () => {
    render(<FunctionList functions={many} />)
    const box = screen.getByLabelText('Filter functions')
    fireEvent.change(box, { target: { value: 'et' } })
    expect(screen.getByText('beta')).toBeInTheDocument()
    expect(screen.getByText('zeta')).toBeInTheDocument()
    expect(screen.queryByText('alpha')).toBeNull()
    expect(screen.getByRole('status')).toHaveTextContent('2 of 6 functions match')
    fireEvent.change(box, { target: { value: 'nope' } })
    expect(screen.getByText(/No function matches/)).toBeInTheDocument()
  })

  it('shows no filter for a short list', () => {
    render(<FunctionList functions={many.slice(0, 2)} />)
    expect(screen.queryByLabelText('Filter functions')).toBeNull()
  })
})
