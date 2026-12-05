import { useEffect, useState } from 'react'
import { allows, dashboardFetch } from '../dashboardApi'
import { errorFromResponse } from '../errorMessage'

// The deployment history is fetched a page at a time (GET /api/deploy/history?limit=&cursor=).
const DEPLOY_PAGE_SIZE = 25

const buildHistoryUrl = (kind, path, withArchive, cursor) => {
  const params = new URLSearchParams()
  if (kind === 'deploy') params.set('limit', String(DEPLOY_PAGE_SIZE))
  if (withArchive) params.set('include_archive', 'true')
  if (cursor) params.set('cursor', cursor)
  const query = params.toString()
  return query ? `${path}?${query}` : path
}

const KINDS = {
  compile: {
    label: 'Compiles',
    path: '/api/compile/history',
    time: (e) => e.compiled_at,
    subject: (e) => e.notebook_filename || 'whole project',
    detail: (e) => [
      Number.isInteger(e.endpoint_count) && `${e.endpoint_count} endpoint${e.endpoint_count === 1 ? '' : 's'}`,
      Number.isInteger(e.dependency_count) && `${e.dependency_count} dependenc${e.dependency_count === 1 ? 'y' : 'ies'}`,
      e.version_id && `version ${e.version_id}`,
    ],
    hash: (e) => e.source_notebook_sha256,
  },
  deploy: {
    label: 'Deployments',
    path: '/api/deploy/history',
    time: (e) => e.deployed_at,
    subject: (e) => e.source_notebook_filename || e.tag || 'deployment',
    detail: (e) => [e.tag && `image ${e.tag}`, e.platform && `platform ${e.platform}`, e.pushed ? 'pushed' : 'built locally'],
    hash: (e) => e.source_notebook_sha256,
  },
}

// Compile and deploy history (GET /api/{compile,deploy}/history). Entries are recorded when an operation
// succeeds; failed attempts are in the governance audit trail, which this panel links to. Only a
// whitelist of fields is shown, so nothing an entry might carry beyond them can leak into the page.
export default function OperationHistory({ caller = null, refreshKey }) {
  const [open, setOpen] = useState(false)
  const [kind, setKind] = useState('compile')
  const [state, setState] = useState({ key: null, status: 'idle', entries: [], error: '', nextCursor: null })
  const [confirming, setConfirming] = useState(false)
  const [clearing, setClearing] = useState(false)
  const [rollbackDigest, setRollbackDigest] = useState(null)
  const [includeArchive, setIncludeArchive] = useState(false)
  const [clusterTargets, setClusterTargets] = useState([])
  const [clusterIndex, setClusterIndex] = useState('')
  const [preview, setPreview] = useState(null)
  const [loadingMore, setLoadingMore] = useState(false)
  const canDeploy = allows(caller, 'deploy')
  const [message, setMessage] = useState(null)
  const canClear = allows(caller, 'clear_history')
  const spec = KINDS[kind]

  const [reloads, setReloads] = useState(0)
  const withArchive = kind === 'deploy' && includeArchive
  const key = `${kind}|${refreshKey}|${reloads}|${withArchive}`
  const loading = open && state.key !== key
  const historyUrl = (cursor) => buildHistoryUrl(kind, spec.path, withArchive, cursor)

  useEffect(() => {
    if (!open) return undefined
    const controller = new AbortController()
    ;(async () => {
      try {
        const response = await dashboardFetch(buildHistoryUrl(kind, spec.path, withArchive), { signal: controller.signal })
        if (!response.ok) throw new Error(await errorFromResponse(response, `Could not load the ${kind} history`))
        const data = await response.json()
        if (!controller.signal.aborted) setState({ key, status: 'ready', entries: Array.isArray(data.entries) ? data.entries : [], error: '', nextCursor: typeof data.next_cursor === 'string' ? data.next_cursor : null })
      } catch (err) {
        if (!controller.signal.aborted) setState({ key, status: 'error', entries: [], error: err.message, nextCursor: null })
      }
    })()
    return () => controller.abort()
  }, [open, key, spec.path, kind, withArchive])

  // The next (older) page, named by the cursor the last page returned; the entries already shown are kept.
  const loadMore = async () => {
    setLoadingMore(true)
    setMessage(null)
    try {
      const response = await dashboardFetch(historyUrl(state.nextCursor))
      if (!response.ok) throw new Error(await errorFromResponse(response, `Could not load more ${kind} history`))
      const data = await response.json()
      const more = Array.isArray(data.entries) ? data.entries : []
      setState((current) => ({ ...current, entries: [...current.entries, ...more], nextCursor: typeof data.next_cursor === 'string' ? data.next_cursor : null }))
    } catch (err) {
      setMessage({ kind: 'error', text: err.message })
    } finally {
      setLoadingMore(false)
    }
  }

  // The clusters this server allows a rollback to reach (GET /api/deploy/rollback/targets); the server enforces the list.
  useEffect(() => {
    if (!open || kind !== 'deploy' || !canDeploy) return undefined
    const controller = new AbortController()
    ;(async () => {
      try {
        const response = await dashboardFetch('/api/deploy/rollback/targets', { signal: controller.signal })
        if (!response.ok) return
        const data = await response.json()
        if (!controller.signal.aborted) setClusterTargets(Array.isArray(data.targets) ? data.targets : [])
      } catch {
        // no target list: the rollback only rewrites kubernetes.yaml
      }
    })()
    return () => controller.abort()
  }, [open, kind, canDeploy])

  const chosen = clusterIndex === '' ? null : clusterTargets[Number(clusterIndex)]
  const targetLabel = (t) => `${t.context || 'current context'}/${t.namespace}/${t.deployment}`
  const rollbackBody = (digest, dryRun) => {
    const body = { image_digest: digest, confirm: true }
    if (chosen) body.cluster = { ...(chosen.context ? { context: chosen.context } : {}), namespace: chosen.namespace, deployment: chosen.deployment, dry_run: dryRun }
    return JSON.stringify(body)
  }
  const stopRollback = () => {
    setRollbackDigest(null)
    setPreview(null)
    setClusterIndex('')
  }

  // A dry run asks the cluster (kubectl --dry-run=server) what it would change; nothing is applied or recorded.
  const previewRollBack = async (digest) => {
    setMessage(null)
    try {
      const response = await dashboardFetch('/api/deploy/rollback', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: rollbackBody(digest, true) })
      if (!response.ok) throw new Error(await errorFromResponse(response, 'The dry run failed'))
      const data = await response.json()
      setPreview({ digest, text: `Dry run: ${targetLabel(chosen)} would be set to ${data.intended_image}. Nothing was changed.` })
    } catch (err) {
      setPreview(null)
      setMessage({ kind: 'error', text: err.message })
    }
  }

  const rollBack = async (digest) => {
    setMessage(null)
    try {
      const response = await dashboardFetch('/api/deploy/rollback', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: rollbackBody(digest, false) })
      if (!response.ok) throw new Error(await errorFromResponse(response, 'Could not roll back the deployment'))
      setMessage({ kind: 'ok', text: chosen ? `${targetLabel(chosen)} and kubernetes.yaml now deploy ${digest.slice(0, 19)}` : `kubernetes.yaml now deploys ${digest.slice(0, 19)}` })
      setReloads((n) => n + 1)
    } catch (err) {
      setMessage({ kind: 'error', text: err.message })
    } finally {
      stopRollback()
    }
  }

  const clear = async () => {
    setClearing(true)
    setMessage(null)
    try {
      const response = await dashboardFetch(spec.path, { method: 'DELETE' })
      if (!response.ok) throw new Error(await errorFromResponse(response, `Could not clear the ${kind} history`))
      const data = await response.json()
      setMessage({ kind: 'ok', text: `Cleared ${data.deleted_count ?? 0} ${kind} history entr${data.deleted_count === 1 ? 'y' : 'ies'}` })
      setConfirming(false)
      setReloads((n) => n + 1)
    } catch (err) {
      setMessage({ kind: 'error', text: err.message })
    } finally {
      setClearing(false)
    }
  }

  return (
    <section aria-label="Compile and deploy history">
      <button type="button" aria-expanded={open} className="text-sm text-blue-400 hover:text-blue-300" onClick={() => setOpen(!open)}>
        {open ? 'Hide history' : 'Show compile and deploy history'}
      </button>
      {open && (
        <div className="mt-3 text-sm text-slate-200">
          <div role="group" aria-label="History type" className="flex gap-3">
            {Object.entries(KINDS).map(([key, value]) => (
              <button key={key} type="button" aria-pressed={kind === key}
                className={kind === key ? 'text-white underline' : 'text-slate-400 hover:text-white'}
                onClick={() => { setKind(key); setConfirming(false); setMessage(null) }}>{value.label}</button>
            ))}
          </div>
          {kind === 'deploy' && (
            <label className="mt-2 flex items-center gap-2 text-xs text-slate-300">
              <input type="checkbox" checked={includeArchive} onChange={(e) => setIncludeArchive(e.target.checked)} />
              Include archived deployments (older rollback targets)
            </label>
          )}
          {loading && <p role="status" className="mt-2 text-slate-400">Loading {kind} history...</p>}
          {!loading && state.status === 'error' && <p role="alert" className="mt-2 text-red-400">❌ {state.error}</p>}
          {!loading && state.status === 'ready' && state.entries.length === 0 && (
            <p className="mt-2 text-slate-400">No {kind} history yet: an entry is recorded each time one succeeds.</p>
          )}
          {!loading && state.status === 'ready' && state.entries.length > 0 && (
            <ul className="mt-2 space-y-1" data-testid={`history-${kind}`}>
              {[...state.entries].reverse().map((entry, index) => (
                <li key={`${spec.time(entry)}-${index}`} className="bg-slate-900 rounded px-3 py-1">
                  <span className="text-emerald-400">✅ Succeeded</span>{' '}
                  <time dateTime={spec.time(entry)}>{spec.time(entry) ? new Date(spec.time(entry)).toLocaleString() : 'unknown time'}</time>{' '}
                  <code>{spec.subject(entry)}</code>
                  {entry.archived && <span className="ml-2 rounded bg-slate-700 px-1 text-xs text-slate-200" title="Aged out of the live history; kept as a rollback target">archived</span>}
                  <span className="ml-2 text-xs text-slate-400">{spec.detail(entry).filter(Boolean).join(' · ')}</span>
                  {spec.hash(entry) && <span className="ml-2 text-xs text-slate-500">sha256 {String(spec.hash(entry)).slice(0, 12)}</span>}
                  {kind === 'deploy' && canDeploy && entry.image_digest && (rollbackDigest === entry.image_digest ? (
                    <span role="alertdialog" aria-label="Confirm rollback" className="ml-2 text-xs">
                      {clusterTargets.length > 0 && (
                        <label className="mr-2">
                          Cluster{' '}
                          <select aria-label="Cluster to roll back" className="bg-slate-800" value={clusterIndex} onChange={(e) => { setClusterIndex(e.target.value); setPreview(null) }}>
                            <option value="">None (kubernetes.yaml only)</option>
                            {clusterTargets.map((t, i) => <option key={targetLabel(t)} value={i}>{targetLabel(t)}</option>)}
                          </select>
                        </label>
                      )}
                      {chosen && <button type="button" className="mr-2 underline text-blue-300" onClick={() => previewRollBack(entry.image_digest)}>Preview (dry run)</button>}
                      {preview && preview.digest === entry.image_digest && <span role="status" className="mr-2 text-emerald-300">{preview.text}</span>}
                      {chosen ? `Roll ${targetLabel(chosen)} back to this image?` : 'Point kubernetes.yaml at this image?'}{' '}
                      <button type="button" className="underline text-red-300" onClick={() => rollBack(entry.image_digest)}>Yes, roll back</button>{' '}
                      <button type="button" className="underline" onClick={stopRollback}>Cancel</button>
                    </span>
                  ) : (
                    <button type="button" className="ml-2 text-xs underline text-blue-300" onClick={() => setRollbackDigest(entry.image_digest)}>Roll back to this image</button>
                  ))}
                </li>
              ))}
            </ul>
          )}
          {!loading && state.status === 'ready' && state.nextCursor && (
            <button type="button" className="mt-2 text-xs underline text-blue-300" disabled={loadingMore} onClick={loadMore}>
              {loadingMore ? 'Loading…' : 'Load older deployments'}
            </button>
          )}
          <p className="mt-2 text-xs text-slate-400">
            Failed attempts are not listed here: <a href="#governance-audit" className="underline text-blue-300">open the audit trail</a>.
          </p>
          {message && (
            <p role={message.kind === 'error' ? 'alert' : 'status'} className={'mt-2 ' + (message.kind === 'error' ? 'text-red-400' : 'text-emerald-400')}>
              {message.kind === 'error' ? '❌ ' : '✅ '}{message.text}
            </p>
          )}
          {!loading && state.status === 'ready' && state.entries.length > 0 && (confirming ? (
            <div role="alertdialog" aria-label={`Clear ${kind} history`} className="mt-2 text-xs">
              <p>Clear the whole {kind} history? This cannot be undone.</p>
              <button type="button" className="text-red-400 hover:text-red-300 mr-3" disabled={clearing} onClick={clear}>
                {clearing ? 'Clearing...' : `Yes, clear ${kind} history`}
              </button>
              <button type="button" className="text-slate-300" onClick={() => setConfirming(false)}>Cancel</button>
            </div>
          ) : (
            <button type="button" className="mt-2 text-xs text-red-400 hover:text-red-300 disabled:opacity-50" disabled={!canClear}
              title={canClear ? undefined : `Your key's ${caller?.scope} scope cannot clear history`}
              onClick={() => setConfirming(true)}>Clear {kind} history</button>
          ))}
        </div>
      )}
    </section>
  )
}
