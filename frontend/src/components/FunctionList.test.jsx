import { render, screen } from '@testing-library/react'
import { describe, it, expect } from 'vitest'
import FunctionList from './FunctionList'

describe('FunctionList', () => {
  it('shows the default value of optional parameters', () => {
    render(<FunctionList functions={[{ name: 'f', args: [{ name: 'a', type: 'int' }, { name: 'tag', type: 'str', default: 'x' }, { name: 'n', default: 0 }] }]} />)
    expect(screen.getByText(/a: int, tag: str = "x", n = 0/)).toBeInTheDocument()
  })
})
