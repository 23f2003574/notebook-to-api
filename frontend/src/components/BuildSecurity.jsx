import { useEffect, useState } from 'react'
import { dashboardFetch } from '../dashboardApi'
import { LIMIT_LABELS, identitySummary, lockSummary, networkSummary, profileSummary } from '../buildInfo'

const TONES = { good: 'text-emerald-300', warn: 'text-amber-300', bad: 'text-red-300', unknown: 'text-slate-400' }

function Row({ term, children, testId }) {
  return (
    <div className="flex flex-col sm:flex-row sm:gap-3" data-testid={testId}>
      <dt className="text-slate-400 sm:w-56 shrink-0">{term}</dt>
      <dd className="text-slate-200">{children}</dd>
    </div>
  )
}

// The state of the dashboard host's own notebook-execution boundary, as GET /api/health proves it (a probe process
// that tries to open sockets), refreshed whenever a compile finishes.
function useNetworkVerification(refreshKey) {
  const [state, setState] = useState({ status: 'loading', network: null })
  useEffect(() => {
    let active = true
    const controller = new AbortController()
    ;(async () => {
      try {
        const response = await dashboardFetch('/api/health', { signal: controller.signal })
        if (!response.ok) throw new Error(String(response.status))
        const body = await response.json()
        if (active) setState({ status: 'ready', network: body?.network ?? null })
      } catch {
        if (active) setState({ status: 'error', network: null })
      }
    })()
    return () => { active = false; controller.abort() }
  }, [refreshKey])
  return state
}

export default function BuildSecurity({ build, pins, refreshKey }) {
  const { status, network } = useNetworkVerification(refreshKey)
  const lock = lockSummary(build, pins)
  const profile = profileSummary(build?.security_profile)
  const identity = identitySummary(build)
  const net = networkSummary(network)

  return (
    <section aria-labelledby="build-security-title" data-testid="build-security" className="space-y-3 text-sm">
      <h3 id="build-security-title" className="sr-only">Build security and reproducibility</h3>
      <dl className="space-y-2">
        <Row term="Dependency lock" testId="build-lock">
          <span className={TONES[lock.tone]}>{lock.label}</span>
          {lock.known && <span className="ml-2 text-slate-400">{lock.reproducible ? '(reproducible)' : '(not reproducible)'}</span>}
          <p className="text-slate-400">{lock.note}</p>
          {lock.target && <p className="text-slate-400">Resolved for {lock.target.platform} · Python {lock.target.python}</p>}
        </Row>
        <Row term="Build identity" testId="build-identity">
          {identity ? (
            <>
              <code title={identity.sha256}>{identity.short}</code>
              <span className="ml-2 text-slate-400">{identity.deterministic ? 'deterministic build' : 'legacy (directory-named) build'}</span>
              {identity.packageName && <span className="ml-2 text-slate-400">package {identity.packageName}</span>}
            </>
          ) : <span className="text-slate-400">Not reported</span>}
        </Row>
        <Row term="Notebook execution" testId="build-profile">
          {profile ? (
            <>
              <span className={profile.isolated ? TONES.good : TONES.warn}>{profile.isolated ? 'Isolated child process' : 'Not isolated'}</span>
              <span className={`ml-2 ${profile.network === 'denied' ? TONES.good : TONES.warn}`}>
                {profile.network === 'denied' ? 'Network denied' : profile.network === 'allowed' ? `Network allowed${profile.declared ? ' (declared at compile time)' : ''}` : 'Network setting not reported'}
              </span>
            </>
          ) : <span className="text-slate-400">Not reported</span>}
        </Row>
        {profile && profile.limits.length > 0 && (
          <Row term="Resource limits" testId="build-limits">
            <ul className="list-none space-y-0.5">
              {profile.limits.map(({ name, value }) => (
                <li key={name}>{LIMIT_LABELS[name] || name}: {value === 0 ? 'unlimited' : value}</li>
              ))}
            </ul>
          </Row>
        )}
        <Row term="Network boundary on this dashboard" testId="build-network">
          {status === 'loading' && <span className="text-slate-400" role="status">Checking…</span>}
          {status === 'error' && <span className="text-amber-300" role="status">Could not read the verification from the backend.</span>}
          {status === 'ready' && (
            <>
              <span className={TONES[net.tone]}>{net.label}</span>
              <p className="text-slate-400">{net.note}</p>
            </>
          )}
        </Row>
      </dl>
    </section>
  )
}
