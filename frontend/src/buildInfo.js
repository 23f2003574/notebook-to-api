// What the dashboard shows about a build, derived only from what the compile reported (POST /api/compile's "build"
// and "dependency_pins") and from GET /api/health: nothing here is a default or an assumption.

const LOCK_LABELS = {
  hash_locked: { label: 'Hash-locked', tone: 'good', note: 'Every dependency, including transitive ones, is pinned with hashes and the image installs with --require-hashes.' },
  no_dependencies: { label: 'No dependencies', tone: 'good', note: 'Nothing to install, so nothing can change.' },
  version_pinned: { label: 'Version-pinned only', tone: 'warn', note: 'Direct versions are pinned, but transitive dependencies and the downloaded files can still change: not reproducible.' },
  hashes_not_enforced: { label: 'Hashes present but not enforced', tone: 'warn', note: 'The image does not install with --require-hashes.' },
  unpinned: { label: 'Unpinned', tone: 'bad', note: 'Some dependencies have no exact version.' },
}

export function lockSummary(build, pins) {
  const lock = build?.dependency_lock || pins?.lock
  if (!lock || typeof lock.state !== 'string') return { known: false, label: 'Not reported', tone: 'unknown', note: 'The compile did not report a dependency lock.' }
  const entry = LOCK_LABELS[lock.state] || { label: lock.state, tone: 'unknown', note: '' }
  return { known: true, state: lock.state, reproducible: lock.reproducible === true, target: lock.target || null, ...entry }
}

const NETWORK_LABELS = {
  verified: { label: 'Verified blocked', tone: 'good', note: 'A probe process installed the filter and could not open a network socket.' },
  failed: { label: 'Verification failed', tone: 'bad', note: 'The filter did not hold, or could not be installed.' },
  unavailable: { label: 'Unavailable on this host', tone: 'warn', note: 'This host cannot install the kernel network filter.' },
  allowed: { label: 'Network allowed (opt-out)', tone: 'warn', note: 'The deployment explicitly allows isolated code to use the network.' },
}

export function networkSummary(network) {
  if (!network || typeof network.state !== 'string') return { known: false, label: 'Not reported', tone: 'unknown', note: 'The backend did not report a network verification.' }
  const entry = NETWORK_LABELS[network.state] || { label: network.state, tone: 'unknown', note: '' }
  return { known: true, state: network.state, verified: network.verified === true, ...entry }
}

export function profileSummary(profile) {
  if (!profile || typeof profile !== 'object') return null
  const limits = profile.resource_limits && typeof profile.resource_limits === 'object' ? profile.resource_limits : {}
  return {
    isolated: profile.isolated_execution === true,
    network: profile.network === 'allowed' ? 'allowed' : profile.network === 'denied' ? 'denied' : 'unknown',
    declared: profile.network_declared === true,
    limits: Object.entries(limits).map(([name, value]) => ({ name, value: Number(value) })),
  }
}

export function identitySummary(build) {
  const identity = build?.artifact_identity
  if (!identity || typeof identity.sha256 !== 'string') return null
  return { sha256: identity.sha256, short: identity.sha256.slice(0, 12), generator: identity.generator_version || null, deterministic: build.deterministic === true, packageName: build.package_name || null }
}

export const LIMIT_LABELS = {
  memory_mb: 'Memory cap (MB)', memory_headroom_mb: 'Memory headroom (MB)', cpu_seconds: 'CPU time (s)',
  max_concurrent_calls: 'Concurrent isolated calls', max_open_files: 'Open files', max_file_mb: 'Largest file (MB)',
}
