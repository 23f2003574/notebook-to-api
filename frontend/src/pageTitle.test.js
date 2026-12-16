import { readFileSync } from 'node:fs'
import { describe, it, expect } from 'vitest'

describe('index.html', () => {
  it('names the page for the browser tab', () => {
    const html = readFileSync('index.html', 'utf8')
    expect(html).toMatch(/<title>Notebook-to-API dashboard<\/title>/)
  })
})
