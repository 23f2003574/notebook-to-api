import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { TOUR_STEPS } from '../tourSteps'
import { forgetTourSeen } from '../tourSeen'
import Dashboard from './Dashboard'

const answer = (body, status = 200) => ({ ok: status < 400, status, json: async () => body, headers: { get: () => null } })
const health = (status = 200) => vi.stubGlobal('fetch', vi.fn(async (url) => (
  String(url).includes('/api/health') ? answer({ status: 'healthy' }, status) : answer({}, status)
)))
const visit = () => render(<Dashboard />)
const tour = () => screen.queryByRole('dialog', { name: /welcome/i })

describe('the dashboard tour', () => {
  beforeEach(() => { forgetTourSeen(); health() })
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

  it('opens on every visit until it is skipped once, then never by itself', async () => {
    for (let i = 0; i < 2; i++) {
      const page = visit()
      expect(await screen.findByRole('dialog', { name: /welcome/i })).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: 'Next' })) // looked at, but neither skipped nor finished
      page.unmount()
    }
    const page = visit()
    fireEvent.click(await screen.findByRole('button', { name: 'Skip tour' }))
    expect(screen.queryByRole('dialog')).toBeNull()
    page.unmount()

    visit()
    await screen.findByText('Running')
    expect(tour()).toBeNull()
  })

  it('can be skipped from any step but the last, whose Done counts as seen too', async () => {
    const page = visit()
    await screen.findByRole('dialog')
    for (const step of TOUR_STEPS.slice(0, -1)) {
      expect(screen.getByRole('dialog', { name: step.title })).toHaveAccessibleDescription(step.text)
      expect(screen.getByRole('button', { name: 'Skip tour' })).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    }
    fireEvent.click(screen.getByRole('button', { name: 'Done' }))
    expect(screen.queryByRole('dialog')).toBeNull()
    page.unmount()
    visit()
    await screen.findByText('Running')
    expect(tour()).toBeNull()
  })

  it('opens again from the Tour button, and Escape skips it', async () => {
    visit()
    fireEvent.click(await screen.findByRole('button', { name: 'Skip tour' }))
    fireEvent.click(screen.getByRole('button', { name: /Tour/ }))
    expect(tour()).toBeInTheDocument()
    fireEvent.keyDown(screen.getByRole('button', { name: 'Next' }), { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('goes back, and starts with the focus on Next', async () => {
    visit()
    await screen.findByRole('dialog')
    expect(screen.queryByRole('button', { name: 'Back' })).toBeNull()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Next' })).toHaveFocus())
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    fireEvent.click(screen.getByRole('button', { name: 'Back' }))
    expect(tour()).toBeInTheDocument()
  })

  it('does not cover the form that asks for the dashboard key', async () => {
    health(401)
    visit()
    expect(await screen.findByLabelText('Dashboard API key')).toBeInTheDocument()
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('still works, and stays closed for this page, when storage is blocked', async () => {
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new Error('blocked') })
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('blocked') })
    const page = visit()
    fireEvent.click(await screen.findByRole('button', { name: 'Skip tour' }))
    page.unmount()
    visit()
    await screen.findByText('Running')
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('points only at parts the page has, apart from the endpoints that appear after an upload', () => {
    const { container } = visit()
    const missing = TOUR_STEPS.map((step) => step.target).filter((name) => name && !container.querySelector(`[data-tour="${name}"]`))
    expect(missing).toEqual(['results'])
  })
})
