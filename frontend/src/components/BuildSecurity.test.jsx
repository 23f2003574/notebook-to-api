import { afterEach, describe, expect, it, vi } from 'vitest'
import axe from 'axe-core'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import BuildSecurity from './BuildSecurity'
import Dashboard from './Dashboard'
import { identitySummary, lockSummary, networkSummary, profileSummary } from '../buildInfo'

const reply = (body, ok = true) => ({ ok, status: ok ? 200 : 500, json: async () => body, headers: { get: () => null } })
const health = (network) => vi.stubGlobal('fetch', vi.fn(async () => reply({ status: 'healthy', network })))
afterEach(() => vi.unstubAllGlobals())

const LOCKED = { state: 'hash_locked', reproducible: true, target: { platform: 'linux/arm64', python: '3.13' } }
const build = (over = {}) => ({
  dependency_lock: LOCKED,
  deterministic: true,
  package_name: 'notebook_app',
  artifact_identity: { sha256: 'a'.repeat(64), generator_version: '0.1.0' },
  security_profile: {
    isolated_execution: true, network: 'denied', network_declared: false, require_network_block: true,
    resource_limits: { memory_headroom_mb: 1024, memory_mb: 0, cpu_seconds: 120, max_concurrent_calls: 8 },
  },
  ...over,
})

describe('BuildSecurity', () => {
  it('shows a hash lock as reproducible and the target it was resolved for', async () => {
    health({ state: 'verified', verified: true })
    render(<BuildSecurity build={build()} pins={null} refreshKey="a" />)
    expect(screen.getByTestId('build-lock')).toHaveTextContent('Hash-locked')
    expect(screen.getByTestId('build-lock')).toHaveTextContent('(reproducible)')
    expect(screen.getByTestId('build-lock')).toHaveTextContent('linux/arm64 · Python 3.13')
  })

  it('distinguishes version-only pinning from a hash lock', () => {
    health({ state: 'verified', verified: true })
    render(<BuildSecurity build={build({ dependency_lock: { state: 'version_pinned', reproducible: false } })} pins={null} refreshKey="a" />)
    expect(screen.getByTestId('build-lock')).toHaveTextContent('Version-pinned only')
    expect(screen.getByTestId('build-lock')).toHaveTextContent('(not reproducible)')
    expect(screen.getByTestId('build-lock')).not.toHaveTextContent('Hash-locked')
  })

  it('falls back to the lock the compile put in dependency_pins', () => {
    health(null)
    render(<BuildSecurity build={null} pins={{ lock: { state: 'unpinned', reproducible: false } }} refreshKey="a" />)
    expect(screen.getByTestId('build-lock')).toHaveTextContent('Unpinned')
  })

  it('shows the artifact identity and whether the build was deterministic', () => {
    health(null)
    render(<BuildSecurity build={build()} pins={null} refreshKey="a" />)
    const row = screen.getByTestId('build-identity')
    expect(row).toHaveTextContent('aaaaaaaaaaaa')
    expect(row).toHaveTextContent('deterministic build')
    expect(row).toHaveTextContent('package notebook_app')
  })

  it('labels a non-deterministic build as legacy', () => {
    health(null)
    render(<BuildSecurity build={build({ deterministic: false, package_name: undefined })} pins={null} refreshKey="a" />)
    expect(screen.getByTestId('build-identity')).toHaveTextContent('legacy (directory-named) build')
  })

  it('shows the security profile and the resource limits, 0 meaning unlimited', () => {
    health(null)
    render(<BuildSecurity build={build()} pins={null} refreshKey="a" />)
    expect(screen.getByTestId('build-profile')).toHaveTextContent('Isolated child process')
    expect(screen.getByTestId('build-profile')).toHaveTextContent('Network denied')
    const limits = screen.getByTestId('build-limits')
    expect(limits).toHaveTextContent('Memory headroom (MB): 1024')
    expect(limits).toHaveTextContent('Memory cap (MB): unlimited')
    expect(limits).toHaveTextContent('CPU time (s): 120')
  })

  it('makes a declared networking opt-out visible', () => {
    health(null)
    const profile = { isolated_execution: true, network: 'allowed', network_declared: true, resource_limits: {} }
    render(<BuildSecurity build={build({ security_profile: profile })} pins={null} refreshKey="a" />)
    expect(screen.getByTestId('build-profile')).toHaveTextContent('Network allowed (declared at compile time)')
  })

  it.each([
    ['verified', { state: 'verified', verified: true }, 'Verified blocked'],
    ['failed', { state: 'failed', verified: false }, 'Verification failed'],
    ['unavailable', { state: 'unavailable', verified: false }, 'Unavailable on this host'],
    ['allowed', { state: 'allowed', verified: false }, 'Network allowed (opt-out)'],
  ])('shows the backend\'s actual %s network verification', async (_name, network, text) => {
    health(network)
    render(<BuildSecurity build={build()} pins={null} refreshKey="a" />)
    await waitFor(() => expect(screen.getByTestId('build-network')).toHaveTextContent(text))
  })

  it('never claims a verification the backend did not report', async () => {
    health(undefined)
    render(<BuildSecurity build={build()} pins={null} refreshKey="a" />)
    await waitFor(() => expect(screen.getByTestId('build-network')).toHaveTextContent('Not reported'))
    expect(screen.getByTestId('build-network')).not.toHaveTextContent('Verified')
  })

  it('has a loading state and an error state for the verification', async () => {
    let release
    vi.stubGlobal('fetch', vi.fn(() => new Promise((resolve) => { release = resolve })))
    const { unmount } = render(<BuildSecurity build={build()} pins={null} refreshKey="a" />)
    expect(screen.getByTestId('build-network')).toHaveTextContent('Checking')
    unmount()
    release?.(reply({}))
    vi.stubGlobal('fetch', vi.fn(async () => reply({}, false)))
    render(<BuildSecurity build={build()} pins={null} refreshKey="b" />)
    await waitFor(() => expect(screen.getByTestId('build-network')).toHaveTextContent('Could not read the verification'))
  })

  it('handles missing metadata safely', () => {
    health(null)
    render(<BuildSecurity build={null} pins={null} refreshKey="a" />)
    expect(screen.getByTestId('build-lock')).toHaveTextContent('Not reported')
    expect(screen.getByTestId('build-identity')).toHaveTextContent('Not reported')
    expect(screen.getByTestId('build-profile')).toHaveTextContent('Not reported')
    expect(screen.queryByTestId('build-limits')).toBeNull()
  })

  it('has no accessibility violations', async () => {
    health({ state: 'verified', verified: true })
    const { container } = render(<BuildSecurity build={build()} pins={null} refreshKey="a" />)
    await waitFor(() => expect(screen.getByTestId('build-network')).toHaveTextContent('Verified blocked'))
    const result = await axe.run(container)
    expect(result.violations).toEqual([])
  })
})

describe('build helpers', () => {
  it('summarises only what was reported', () => {
    expect(lockSummary(null, null).known).toBe(false)
    expect(lockSummary({ dependency_lock: { state: 'weird' } }, null).label).toBe('weird')
    expect(networkSummary({ state: 'verified', verified: false }).verified).toBe(false)
    expect(profileSummary('nope')).toBeNull()
    expect(profileSummary({ network: 'denied', isolated_execution: true }).limits).toEqual([])
    expect(identitySummary({ artifact_identity: {} })).toBeNull()
  })
})

describe('Dashboard compile with a networking declaration', () => {
  const json = (body) => ({ ok: true, status: 200, json: async () => body })

  function setup() {
    const compiles = []
    vi.stubGlobal('fetch', vi.fn(async (url, init = {}) => {
      if (/\/api\/health$/.test(url)) return json({ status: 'healthy', network: { state: 'verified', verified: true } })
      if (/\/api\/upload$/.test(url)) return json({ filename: init.body.get('file').name })
      if (/\/api\/inspect$/.test(url)) return json({ functions: [{ name: 'f' }], endpoints: [], generated_files: [] })
      if (/\/api\/compile$/.test(url)) {
        compiles.push(JSON.parse(init.body))
        return json({
          functions: [{ name: 'f' }], dependencies: [], endpoints: [], generated_files: [],
          dependency_pins: { pinned: [], unpinned: [], lock: { state: 'version_pinned', reproducible: false } },
          build: build({ dependency_lock: { state: 'version_pinned', reproducible: false } }),
        })
      }
      return json({})
    }))
    const view = render(<Dashboard />)
    fireEvent.change(view.container.querySelector('input[type=file]'), { target: { files: [new File(['{}'], 'n.ipynb')] } })
    return compiles
  }

  it('sends allow_network only when the box is ticked, and the secure default is visible', async () => {
    const compiles = setup()
    const box = await screen.findByLabelText('This notebook needs network access')
    expect(box.checked).toBe(false)
    expect(screen.getByText(/Off by default: the compiled app runs notebook code in an isolated process with no network/)).toBeTruthy()
    const compile = await screen.findByRole('button', { name: /Compile/ })
    await waitFor(() => expect(compile.disabled).toBe(false))
    fireEvent.click(compile)
    await waitFor(() => expect(compiles).toHaveLength(1))
    expect('allow_network' in compiles[0]).toBe(false)
    expect(await screen.findByTestId('build-security')).toBeTruthy()
    fireEvent.click(box)
    fireEvent.click(screen.getByRole('button', { name: /Compile/ }))
    await waitFor(() => expect(compiles).toHaveLength(2))
    expect(compiles[1].allow_network).toBe(true)
  })

  it('shows the build the compile reported', async () => {
    setup()
    const compile = await screen.findByRole('button', { name: /Compile/ })
    await waitFor(() => expect(compile.disabled).toBe(false))
    fireEvent.click(compile)
    expect(await screen.findByTestId('build-lock')).toHaveTextContent('Version-pinned only')
    expect(screen.getByTestId('build-identity')).toHaveTextContent('deterministic build')
  })
})
