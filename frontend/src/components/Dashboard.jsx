import { failureLines, unverifiedLines } from '../compileFailure'
import KeyExpiryNotice from './KeyExpiryNotice'
import { useEffect, useRef, useState } from 'react'
import LiquidHeader from './LiquidHeader'
import NotebookUpload from './NotebookUpload'
import OperationHistory from './OperationHistory'
import StoragePanel from './StoragePanel'
import DeploymentPreview from './DeploymentPreview'
import LibraryValidation from './LibraryValidation'
import NotebookLibrary from './NotebookLibrary'
import GovernanceAudit from './GovernanceAudit'
import { allows, appUrl, configError, dashboardApiUrl, dashboardFetch, fetchCaller, getDashboardKey, setDashboardKey } from '../dashboardApi'
import { errorFromResponse } from '../errorMessage'
import FunctionList from './FunctionList'
import Diagnostics from './Diagnostics'
import BuildSecurity from './BuildSecurity'
import DeploymentChecks from './DeploymentChecks'
import ReleaseCheck from './ReleaseCheck'
import Tour from './Tour'
import { markTourSeen, tourSeen } from '../tourSeen'
import { diagnosticsFrom, emptyDiagnostics } from '../diagnostics'
import CompilationLogs from './CompilationLogs'
import EndpointTester from "./EndpointTester"
import { usePersistedState } from '../usePersistedState'
import { useElapsedSeconds } from '../useElapsedSeconds'
import { usePageTitle } from '../usePageTitle'
import { useUnsavedWorkGuard } from '../useUnsavedWorkGuard'

// Backend lists are used only when well formed; anything else counts as "not returned".
const asList = (value) => (Array.isArray(value) ? value : [])
const asEndpoints = (value) => asList(value).filter((e) => e && typeof e.path === 'string')
const asFiles = (value) => asList(value).filter((f) => typeof f === 'string')

// Presentation only: the file names themselves always come from the backend response.
function fileIcon(name) {
  if (name.endsWith('.py')) return '🐍'
  if (name === 'Dockerfile' || name.startsWith('docker-compose')) return '🐳'
  if (name.endsWith('.md')) return '📖'
  if (name.endsWith('.txt')) return '📋'
  if (/\.(ya?ml)$/.test(name)) return '⚙️'
  return '📄'
}

// A link target built from the configured URLs; a bad configuration (reported in the banner
// below) leaves the link without a target instead of breaking the page.
const linkTo = (build, path) => {
  try { return build(path) } catch { return undefined }
}

const HEALTH_POLL_MS = 15000
const HEALTH_TIMEOUT_MS = 5000

// Backend health as reported by GET /api/health: 'checking' until the first answer,
// 'running' only for a successful response whose status is "healthy", else 'unavailable'.
function useBackendHealth() {
  const [status, setStatus] = useState('checking')

  useEffect(() => {
    let active = true
    let latest = 0
    let controller = null

    const check = async () => {
      const id = ++latest
      controller?.abort()
      const current = new AbortController()
      controller = current
      const timer = setTimeout(() => current.abort(), HEALTH_TIMEOUT_MS)
      let next = 'unavailable'
      try {
        const response = await dashboardFetch('/api/health', {
          signal: current.signal
        })
        if (response.status === 401) {
          next = getDashboardKey() ? 'rejected' : 'locked'
        } else if (response.ok) {
          const body = await response.json()
          if (body && body.status === 'healthy') next = 'running'
        }
      } catch {
        // network failure, timeout, abort or unreadable body: unavailable
      } finally {
        clearTimeout(timer)
      }
      if (active && id === latest) setStatus(next)
    }

    check()
    const interval = setInterval(check, HEALTH_POLL_MS)
    return () => {
      active = false
      clearInterval(interval)
      controller?.abort()
    }
  }, [])

  return status
}

// Shown when the backend answers 401: the key is kept for this tab only, then the page reloads.
// The key is never rendered back, and an empty submission clears it.
function DashboardKeyForm({ rejected }) {
  const [value, setValue] = useState('')
  const save = (event) => {
    event.preventDefault()
    setDashboardKey(value)
    window.location.reload()
  }
  return (
    <form onSubmit={save} className="flex gap-2 justify-end mb-2">
      <label className="sr-only" htmlFor="dashboard-key">Dashboard API key</label>
      <input
        id="dashboard-key"
        type="password"
        autoComplete="off"
        value={value}
        onChange={(e) => setValue(e.target.value)}
        placeholder="Dashboard API key"
        className="px-2 py-1 rounded bg-slate-800 text-white text-sm border border-slate-600"
      />
      <button type="submit" className="bg-emerald-600 hover:bg-emerald-700 text-white text-sm px-3 py-1 rounded">
        {rejected ? 'Replace key' : 'Unlock'}
      </button>
    </form>
  )
}

const FILES_MESSAGES = {
  none: 'No files generated yet. Compile this notebook to generate them.',
  other_notebook: 'The generated files on the server belong to a different notebook. Compile this one to generate its files.',
  failed: 'Compilation failed, so there are no generated files to show.'
}

const HEALTH_DISPLAY = {
  checking: { label: 'Checking…', icon: '🟡', color: 'text-amber-400' },
  running: { label: 'Running', icon: '🟢', color: 'text-emerald-400' },
  locked: { label: 'API key required', icon: '🔒', color: 'text-amber-400' },
  rejected: { label: 'API key rejected', icon: '🔒', color: 'text-red-400' },
  unavailable: { label: 'Unavailable', icon: '🔴', color: 'text-red-400' }
}

export default function Dashboard() {
  const backendStatus = useBackendHealth()
  const [caller, setCaller] = useState(null) // GET /api/whoami, once the backend accepts the key
  useEffect(() => {
    if (backendStatus !== 'running') return undefined
    const controller = new AbortController()
    fetchCaller(controller.signal).then((body) => { if (!controller.signal.aborted) setCaller(body) })
    return () => controller.abort()
  }, [backendStatus])
  const health = HEALTH_DISPLAY[backendStatus]
  // null: not decided by the person yet, so the tour opens by itself once the dashboard can be used (not over the key form).
  const [tourOpen, setTourOpen] = useState(null)
  const [greeted, setGreeted] = useState(false)
  if (backendStatus === 'running' && !greeted) setGreeted(true)
  const showTour = tourOpen ?? (greeted && !tourSeen())
  const closeTour = () => {
    markTourSeen()
    setTourOpen(false)
  }
  const settingsError = configError()
  const [uploadedNotebook, setUploadedNotebook] = useState(null)
  const [pinVersions, setPinVersions] = usePersistedState('compile.pinVersions', false)
  const [allowNetwork, setAllowNetwork] = useState(false)
  // Not remembered between visits: accepting a broken app is a choice for one compile.
  const [compileAnyway, setCompileAnyway] = useState(false)
  const [build, setBuild] = useState(null)
  const [requirePinned, setRequirePinned] = usePersistedState('compile.requirePinned', false)
  const [functions, setFunctions] = useState([])
  const [diagnostics, setDiagnostics] = useState(emptyDiagnostics)
  const [logs, setLogs] = useState([])
  const [isCompiling, setIsCompiling] = useState(false)
  useUnsavedWorkGuard(isCompiling)
  const compileSeconds = useElapsedSeconds(isCompiling)
  usePageTitle({ compiling: isCompiling, backendStatus })
  const [lastCompiled, setLastCompiled] = useState(null)
  const [auditSequence, setAuditSequence] = useState(null)
  const [endpoints, setEndpoints] = useState([]) // [{ path, method, ... }] as returned by the backend
  const [generatedFiles, setGeneratedFiles] = useState([])
  // Why the file list is what it is: null until known, then 'generated', 'none' (nothing
  // compiled yet), 'other_notebook' (the output belongs to another notebook) or 'failed'.
  const [filesStatus, setFilesStatus] = useState(null)

  // Inspect and compile each describe one notebook. Starting new work (a fresh upload, or a
  // compile) supersedes whatever is still in flight: its request is aborted and, should its
  // response still arrive, it is ignored, so an older notebook's functions, endpoints, files
  // and logs can never replace the current ones. Unmounting supersedes everything.
  const workRef = useRef({ id: 0, controller: null })
  const beginWork = () => {
    workRef.current.controller?.abort()
    const controller = new AbortController()
    workRef.current = { id: workRef.current.id + 1, controller }
    return { id: workRef.current.id, signal: controller.signal }
  }
  const isCurrent = (work) => workRef.current.id === work.id
  useEffect(() => () => {
    workRef.current.id += 1
    workRef.current.controller?.abort()
  }, [])

  const handleUploadSuccess = async (response) => {
    const work = beginWork()
    setIsCompiling(false)
    // The previous notebook's results must not stay on screen as if they were this one's.
    setFunctions([])
    setDiagnostics(emptyDiagnostics)
    setEndpoints([])
    setGeneratedFiles([])
    setFilesStatus(null)
    setUploadedNotebook(response.filename)
    setLogs(['✅ Notebook uploaded successfully', '🔍 Inspecting notebook...'])

    try {
      const inspectResponse = await dashboardFetch('/api/inspect', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ notebook_path: response.filename }),
        signal: work.signal
      })

      if (!isCurrent(work)) return
      if (inspectResponse.ok) {
        const inspectData = await inspectResponse.json()
        if (!isCurrent(work)) return
        setFunctions(inspectData.functions || [])
        setDiagnostics(diagnosticsFrom(inspectData))
        const returnedEndpoints = asEndpoints(inspectData.endpoints)
        setEndpoints(returnedEndpoints)
        const files = asFiles(inspectData.generated_files)
        setGeneratedFiles(files)
        setFilesStatus(files.length > 0 ? 'generated' : (inspectData.generated_files_status === 'other_notebook' ? 'other_notebook' : 'none'))
        setLogs([
          '✅ Upload successful',
          '📦 Found ' + (inspectData.functions?.length || 0) + ' functions',
          '🚀 Generated ' + returnedEndpoints.length + ' endpoints'
        ])
      } else {
        const detail = await errorFromResponse(inspectResponse, 'Unknown error')
        if (!isCurrent(work)) return
        setLogs(['⚠️ Upload succeeded', '❌ Inspection failed: ' + detail])
      }
    } catch (error) {
      if (!isCurrent(work)) return
      setLogs(['⚠️ Upload succeeded', '❌ Inspection error: ' + error.message])
    }
  }

  const handleCompile = async () => {
    if (!uploadedNotebook) {
      setLogs(['❌ No notebook uploaded'])
      return
    }

    const work = beginWork()
    setIsCompiling(true)
    setLogs(['🔄 Starting compilation...'])
    setBuild(null)

    try {
      const response = await dashboardFetch('/api/compile', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          notebook_path: uploadedNotebook, per_notebook: true,
          ...(pinVersions ? { resolve_versions: true } : {}),
          ...(requirePinned ? { require_pinned: true } : {}),
          ...(allowNetwork ? { allow_network: true } : {}),
          ...(compileAnyway ? { allow_import_errors: true } : {})
        }),
        signal: work.signal
      })

      if (!isCurrent(work)) return
      if (response.ok) {
        const data = await response.json()
        if (!isCurrent(work)) return
        setFunctions(data.functions || [])
        setDiagnostics(diagnosticsFrom(data))
        if (Array.isArray(data.endpoints)) setEndpoints(asEndpoints(data.endpoints))
        if (Array.isArray(data.generated_files)) {
          const files = asFiles(data.generated_files)
          setGeneratedFiles(files)
          setFilesStatus(files.length > 0 ? 'generated' : 'none')
        }
        setLogs([
          ...(data.import_validation?.status === 'failed'
            ? ['⚠️ ' + data.message]
            : data.import_validation?.status === 'unverified'
              ? unverifiedLines(data.import_validation, data.failure_location)
              : ['✅ Compilation successful']),
          '📦 Generated ' + (data.functions?.length || 0) + ' functions',
          '📚 Dependencies: ' + (data.dependencies?.join(', ') || 'none'),
          ...(data.dependency_pins
            ? ['📌 Pinned: ' + data.dependency_pins.pinned.length + ', unpinned: ' + (data.dependency_pins.unpinned.join(', ') || 'none')]
            : [])
        ])
        setBuild({ build: data.build || null, pins: data.dependency_pins || null })
        setLastCompiled(new Date().toLocaleTimeString())
        setAuditSequence(data.governance_audit?.sequence ?? null)
      } else {
        setAuditSequence(Number(response.headers?.get?.('X-Governance-Audit-Sequence')) || null)
        const copy = typeof response.clone === 'function' ? response.clone() : null
        const detail = await errorFromResponse(response, 'Unknown error')
        const failedBody = copy ? await copy.json().catch(() => undefined) : undefined
        if (!isCurrent(work)) return
        setGeneratedFiles([])
        setFilesStatus('failed')
        setLogs(failureLines(failedBody, detail))
      }
    } catch (error) {
      if (!isCurrent(work)) return
      setGeneratedFiles([])
      setFilesStatus('failed')
      setLogs(['❌ Error: ' + error.message])
    } finally {
      if (isCurrent(work)) setIsCompiling(false)
    }
  }

  const endpointPaths = endpoints.map(endpoint => endpoint.path)

  return (
    <div className="min-h-screen bg-gradient-to-br from-slate-900 to-slate-800">
      <a href="#main-content" className="sr-only focus:not-sr-only focus:absolute focus:z-50 focus:p-2 focus:bg-white focus:text-black">
        Skip to main content
      </a>
      <LiquidHeader>
          <div className="flex items-center justify-between">
            <div>
              <h1 className="text-4xl font-bold text-white mb-2">📓 notebook-to-api</h1>
              <p className="text-slate-200">Transform Jupyter notebooks into production-ready APIs</p>
            </div>
            <div className="text-right">
              <p className="text-sm text-slate-200 mb-2" role="status" aria-live="polite">
                Backend:
                <span className={health.color + ' font-semibold'}>
                  {' '}<span aria-hidden="true">{health.icon}</span> {health.label}
                </span>
              </p>
              {(backendStatus === 'locked' || backendStatus === 'rejected') && (
                <DashboardKeyForm rejected={backendStatus === 'rejected'} />
              )}
              {caller && caller.authenticated && (
                <p className="text-sm text-slate-200 mr-3" data-testid="caller">
                  Signed in as <strong>{caller.name}</strong> ({caller.scope} access)
                </p>
              )}
              <KeyExpiryNotice caller={caller} />
              {backendStatus !== 'locked' && getDashboardKey() && (
                <button
                  type="button"
                  onClick={() => { setDashboardKey(''); window.location.reload() }}
                  className="text-sm text-slate-200 underline mr-3"
                >
                  Forget key
                </button>
              )}
              <button type="button" data-tour="tour-button" onClick={() => setTourOpen(true)}
                className="mr-2 bg-slate-700 hover:bg-slate-600 text-white text-sm px-3 py-2 rounded transition">
                🧭 Tour
              </button>
              <a href={linkTo(dashboardApiUrl, '/docs')} target="_blank" rel="noopener noreferrer" className="inline-block bg-emerald-600 hover:bg-emerald-700 text-white text-sm px-3 py-2 rounded transition">
                📖 Open API Docs
              </a>
            </div>
          </div>
      </LiquidHeader>

      {settingsError && (
        <div role="alert" className="max-w-7xl mx-auto mt-6 px-4 py-3 rounded border border-red-500 bg-red-950/40 text-red-300 text-sm">
          ⚙️ Dashboard configuration problem: {settingsError}
        </div>
      )}

      <main id="main-content" tabIndex={-1} className="max-w-7xl mx-auto px-6 py-8">
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">

          <div className="lg:col-span-2 space-y-6">

            <div data-tour="upload" className="bg-slate-800 rounded-lg border border-slate-700 p-6 hover:border-slate-600 transition">
              <h2 className="text-xl font-semibold text-white mb-4">📤 Upload Notebook</h2>
              <NotebookUpload onSuccess={handleUploadSuccess} caller={caller} />
              {uploadedNotebook && (
                <p className="mt-4 text-sm text-emerald-400">
                  ✅ Uploaded: <code className="bg-slate-900 px-2 py-1 rounded ml-2">{uploadedNotebook}</code>
                </p>
              )}
            </div>

            <div data-tour="library" className="bg-slate-800 rounded-lg border border-slate-700 p-6 hover:border-slate-600 transition">
              <h2 className="text-xl font-semibold text-white mb-4">📚 Your Notebooks</h2>
              <NotebookLibrary caller={caller} onOpen={handleUploadSuccess} refreshKey={`${uploadedNotebook}|${lastCompiled}`} onAudit={setAuditSequence} />
              <div className="mt-4"><LibraryValidation refreshKey={`${uploadedNotebook}|${lastCompiled}`} /></div>
            </div>

            <div data-tour="files" className="bg-slate-800 rounded-lg border border-slate-700 p-6 hover:border-slate-600 transition">
              <h2 className="text-xl font-semibold text-white mb-4">📦 Deployment files</h2>
              <DeploymentPreview notebook={uploadedNotebook} />
            </div>

            <div className="bg-slate-800 rounded-lg border border-slate-700 p-6 hover:border-slate-600 transition">
              <h2 className="text-xl font-semibold text-white mb-4">💾 Storage</h2>
              <StoragePanel refreshKey={`${uploadedNotebook}|${lastCompiled}`} />
            </div>

            <div className="bg-slate-800 rounded-lg border border-slate-700 p-6 hover:border-slate-600 transition">
              <h2 className="text-xl font-semibold text-white mb-4">🕘 History</h2>
              <OperationHistory caller={caller} refreshKey={`${uploadedNotebook}|${lastCompiled}`} />
            </div>

            <div data-tour="compile" className="bg-slate-800 rounded-lg border border-slate-700 p-6 hover:border-slate-600 transition">
              <h2 className="text-xl font-semibold text-white mb-4">⚙️ Compile</h2>
              <label className="flex items-center gap-2 text-sm text-slate-300 mb-2">
                <input type="checkbox" checked={pinVersions} onChange={(e) => setPinVersions(e.target.checked)} />
                Pin dependency versions (needs network)
              </label>
              <label className="flex items-center gap-2 text-sm text-slate-300 mb-3">
                <input type="checkbox" checked={requirePinned} onChange={(e) => setRequirePinned(e.target.checked)} />
                Fail if any dependency is unpinned
              </label>
              <label className="flex items-start gap-2 text-sm text-slate-300 mb-1">
                <input type="checkbox" className="mt-1" checked={allowNetwork} onChange={(e) => setAllowNetwork(e.target.checked)} />
                <span>This notebook needs network access</span>
              </label>
              <p className="text-xs text-slate-400 mb-3 ml-6">
                Off by default: the compiled app runs notebook code in an isolated process with no network and refuses to
                start if that cannot be verified. Tick this only for a notebook that must call out; the choice is recorded
                with the build.
              </p>
              <label className="flex items-start gap-2 text-sm text-slate-300 mb-3">
                <input type="checkbox" className="mt-1" checked={compileAnyway} onChange={(e) => setCompileAnyway(e.target.checked)} />
                <span>Compile anyway if the notebook fails on import (its endpoints will fail until it is fixed)</span>
              </label>
              <button
                onClick={handleCompile}
                disabled={!uploadedNotebook || isCompiling || !allows(caller, 'compile')}
                title={allows(caller, 'compile') ? undefined : `Your key's ${caller.scope} scope cannot compile`}
                className="w-full bg-blue-600 hover:bg-blue-700 disabled:bg-slate-600 disabled:cursor-not-allowed text-white font-semibold py-3 px-6 rounded-lg transition"
              >
                {isCompiling ? `🔄 Compiling... ${compileSeconds}s` : '🚀 Compile Now'}
              </button>
              {lastCompiled && (
                <p className="text-sm text-emerald-400 mt-3">⏱ Last compiled: {lastCompiled}</p>
              )}
              {auditSequence && (
                <a href="#governance-audit" className="block text-sm text-blue-300 underline mt-2"
                  data-testid="audit-link">View audit record #{auditSequence}</a>
              )}
            </div>

            {endpoints.length > 0 && (
              <div data-tour="results" className="bg-slate-800 rounded-lg border border-slate-700 p-6">
                <h2 className="text-xl font-semibold text-white mb-4">
                  🚀 Generated Endpoints <span className="ml-1 bg-emerald-600 text-white text-sm font-bold px-3 py-1 rounded-full">{endpoints.length}</span>
                </h2>
                <div className="space-y-2">
                  {endpoints.map(({ path: endpoint, method }) => (
                    <div key={endpoint} className="flex items-center justify-between bg-slate-900 border border-slate-700 rounded-lg px-4 py-3 hover:border-emerald-500 transition">
                      <div className="flex items-center gap-4">
                        <span className="bg-emerald-600 text-white text-xs font-bold px-2 py-1 rounded">{method || 'POST'}</span>
                        <span className="text-emerald-400 font-mono">{endpoint}</span>
                      </div>
                      <button
                        onClick={() => {
                          navigator.clipboard.writeText(endpoint)
                          setLogs(['📋 Copied ' + endpoint])
                        }}
                        className="bg-slate-700 hover:bg-slate-600 text-white text-sm px-3 py-1 rounded"
                      >
                        Copy
                      </button>
                    </div>
                  ))}
                </div>
              </div>
            )}

            {functions.length > 0 && (
              <div className="bg-slate-800 rounded-lg border border-slate-700 p-6">
                <h2 className="text-xl font-semibold text-white mb-4">
                  🔧 Extracted Functions <span className="ml-1 bg-blue-600 text-white text-sm font-bold px-3 py-1 rounded-full">{functions.length}</span>
                </h2>
                <FunctionList functions={functions} />
              </div>
            )}

            {build && (
              <div className="bg-slate-800 rounded-lg border border-slate-700 p-6">
                <h2 className="text-xl font-semibold text-white mb-4">🔒 Build security</h2>
                <BuildSecurity build={build.build} pins={build.pins} refreshKey={lastCompiled} />
                <div className="mt-4 border-t border-slate-700 pt-4">
                  <DeploymentChecks notebook={uploadedNotebook} refreshKey={lastCompiled} />
                </div>
              </div>
            )}

            {uploadedNotebook && (build || filesStatus === 'generated') && (
              <div className="bg-slate-800 rounded-lg border border-slate-700 p-6">
                <ReleaseCheck key={uploadedNotebook} notebook={uploadedNotebook} />
              </div>
            )}

            {(diagnostics.skipped.length > 0 || diagnostics.inferredBackground.length > 0 || diagnostics.warnings.length > 0) && (
              <div className="bg-slate-800 rounded-lg border border-slate-700 p-6">
                <h2 className="text-xl font-semibold text-white mb-4">🩺 Diagnostics</h2>
                <Diagnostics diagnostics={diagnostics} />
              </div>
            )}

            {(generatedFiles.length > 0 || ['none', 'other_notebook', 'failed'].includes(filesStatus)) && (
              <div className="bg-slate-800 rounded-lg border border-slate-700 p-6">
                <div className="flex items-center justify-between mb-4">
                  <h2 className="text-xl font-semibold text-white">📦 Generated Files</h2>
                  <a href={linkTo(appUrl, '/docs')} target="_blank" rel="noopener noreferrer" className="bg-blue-600 hover:bg-blue-700 text-white text-sm px-3 py-2 rounded transition">
                    🌐 Open API
                  </a>
                </div>
                {generatedFiles.length === 0 && (
                  <p className="text-slate-400 text-sm" role="status">{FILES_MESSAGES[filesStatus]}</p>
                )}
                <div className="space-y-2">
                  {generatedFiles.map((name) => (
                    <div key={name} className="bg-slate-900 rounded px-4 py-2 text-slate-300 flex items-center gap-2">
                      <span>{fileIcon(name)}</span>
                      <span>{name}</span>
                    </div>
                  ))}
                </div>
              </div>
            )}
            {endpoints.length > 0 && (
              <EndpointTester
                endpoints={endpointPaths}
                functions={functions}
              />
            )}
          </div>

          <div className="lg:col-span-1">
            <div data-tour="logs" className="bg-slate-800 rounded-lg border border-slate-700 p-6 sticky top-6">
              <h2 className="text-xl font-semibold text-white mb-4">📜 Logs</h2>
              <CompilationLogs logs={logs} busy={isCompiling} />
            </div>

            <div className="bg-slate-800 rounded-lg border border-slate-700 p-6 mt-6">
              <h2 id="governance-audit" className="text-xl font-semibold text-white mb-4">🛡 Governance Audit</h2>
              <GovernanceAudit refreshKey={`${lastCompiled}|${auditSequence}`} focusSequence={auditSequence} />
            </div>
          </div>

        </div>
      </main>

      {showTour && <Tour onClose={closeTour} />}
    </div>
  )
}