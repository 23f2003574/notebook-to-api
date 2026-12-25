import { useEffect, useState } from 'react'
import {
  cancelReleaseCheck, checkTime, getReleaseCheck, isFinished, listReleaseChecks, listUploadedNotebooks, startReleaseCheck,
  statusTone,
} from '../releaseChecks'

const TONES = {
  passed: 'text-emerald-300', warnings: 'text-amber-300', failed: 'text-red-300', skipped: 'text-slate-400', running: 'text-sky-300',
}
const POLL_MS = 1000

// Release acceptance for the uploaded notebook, run by the dashboard in the background: the same stages
// `notebook-to-api release-check` reports, shown as they finish, with a way to cancel. Give it key={notebook}, so a
// different notebook starts with a clean panel. On mount it shows the notebook's latest check (and keeps following
// one still running, so a reload loses nothing) and the earlier ones.
export default function ReleaseCheck({ notebook, pollMs = POLL_MS }) {
  const [task, setTask] = useState(null)
  const [history, setHistory] = useState([])
  const [live, setLive] = useState(true)
  const [reproducible, setReproducible] = useState(false)
  const [project, setProject] = useState(false)
  const [others, setOthers] = useState(null)  // the other uploaded notebooks, loaded when a project release is chosen
  const [together, setTogether] = useState([])
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(false)
  const taskId = task && !isFinished(task.status) ? task.task_id : null
  useEffect(() => {
    if (!notebook) return undefined
    let active = true
    const controller = new AbortController()
    listReleaseChecks(notebook, { limit: 6, signal: controller.signal })
      .then((checks) => {
        if (!active) return
        setHistory(checks)
        setTask((current) => current || checks[0] || null)
      })
      .catch((exc) => { if (active && exc?.name !== 'AbortError' && exc?.status !== 404) setError(exc.message) })
    return () => { active = false; controller.abort() }
  }, [notebook])
  useEffect(() => {
    if (!taskId) return undefined
    let active = true
    const controller = new AbortController()
    const timer = setInterval(async () => {
      try {
        const next = await getReleaseCheck(taskId, { signal: controller.signal })
        if (active) setTask(next)
      } catch (exc) {
        if (active && exc?.name !== 'AbortError') setError(exc.message)
      }
    }, pollMs)
    return () => { active = false; clearInterval(timer); controller.abort() }
  }, [taskId, pollMs])

  async function start() {
    setBusy(true)
    setError(null)
    try {
      const started = await startReleaseCheck(notebook, { live, reproducible, together: project ? together : [] })
      setHistory((previous) => (task ? [task, ...previous.filter((c) => c.task_id !== task.task_id)] : previous))
      setTask(started)
    } catch (exc) {
      setError(exc.message)
    } finally {
      setBusy(false)
    }
  }

  async function chooseProject(checked) {
    setProject(checked)
    if (checked && others === null) {
      const names = await listUploadedNotebooks().catch(() => [])
      setOthers(names.filter((name) => name !== notebook))
    }
  }

  const toggle = (name) => setTogether((current) => (current.includes(name) ? current.filter((n) => n !== name) : [...current, name]))

  async function cancel() {
    try {
      setTask(await cancelReleaseCheck(task.task_id))
    } catch (exc) {
      setError(exc.message)
    }
  }

  const running = Boolean(taskId)
  const earlier = history.filter((check) => check.task_id !== task?.task_id).slice(0, 5)
  return (
    <section aria-labelledby="release-check-title" data-testid="release-check" className="space-y-2 text-sm">
      <h3 id="release-check-title" className="text-slate-200 font-medium">
        Release check
        {task && <>: <span className={TONES[statusTone(task.status)]} data-testid="release-check-status">{task.status}</span></>}
      </h3>
      <p className="text-slate-400">
        Compiles a fresh copy, validates it{live ? ', runs it and calls it through the generated clients' : ''}, without
        touching the compiled app above.
      </p>
      <div className="flex flex-wrap items-center gap-3">
        <label className="flex items-center gap-2 text-slate-300">
          <input type="checkbox" checked={live} disabled={running} onChange={(e) => setLive(e.target.checked)} />
          Run the compiled app (live checks)
        </label>
        <label className="flex items-center gap-2 text-slate-300">
          <input type="checkbox" checked={reproducible} disabled={running} onChange={(e) => setReproducible(e.target.checked)} />
          Check the build is reproducible
        </label>
        <label className="flex items-center gap-2 text-slate-300">
          <input type="checkbox" checked={project} disabled={running} onChange={(e) => chooseProject(e.target.checked)} />
          Release with other notebooks (project)
        </label>
        {running ? (
          <button type="button" onClick={cancel} disabled={task.status === 'cancelling'} data-testid="release-check-cancel"
            className="px-3 py-1 rounded bg-slate-700 text-white hover:bg-slate-600 disabled:opacity-50">
            {task.status === 'cancelling' ? 'Cancelling…' : 'Cancel'}
          </button>
        ) : (
          <button type="button" onClick={start} disabled={busy || !notebook} data-testid="release-check-start"
            className="px-3 py-1 rounded bg-blue-600 text-white hover:bg-blue-500 disabled:opacity-50">
            {busy ? 'Starting…' : task ? 'Run again' : 'Run release check'}
          </button>
        )}
      </div>
      {project && (
        <fieldset className="pl-4" data-testid="release-check-project" disabled={running}>
          <legend className="text-slate-300">Released together with {notebook}:</legend>
          {others === null && <p className="text-slate-400">Loading your notebooks…</p>}
          {others !== null && others.length === 0 && <p className="text-slate-400">No other uploaded notebooks.</p>}
          {(others || []).map((name) => (
            <label key={name} className="flex items-center gap-2 text-slate-300">
              <input type="checkbox" checked={together.includes(name)} onChange={() => toggle(name)} />
              {name}
            </label>
          ))}
        </fieldset>
      )}
      {error && <p className="text-red-300" role="alert" data-testid="release-check-error">{error}</p>}
      {task?.error && <p className="text-red-300" data-testid="release-check-task-error">{task.error}</p>}
      {task && task.stages.length > 0 && (
        <ol className="space-y-1" aria-label="Release check stages" data-testid="release-check-stages">
          {task.stages.map((stage, index) => (
            <li key={`${stage.stage}-${index}`} data-testid="release-check-stage" data-status={stage.status}>
              <span className={TONES[statusTone(stage.status)]}>{stage.status}</span>
              <span className="ml-2 text-slate-200">{stage.stage}</span>
              {stage.status !== 'passed' && stage.message && <span className="block pl-4 text-slate-400">{stage.message}</span>}
            </li>
          ))}
        </ol>
      )}
      {running && task.stages.length === 0 && <p className="text-slate-400" data-testid="release-check-waiting">Compiling…</p>}
      <p className="sr-only" role="status" aria-live="polite" data-testid="release-check-announce">
        {task ? `Release check ${task.status}${task.stages.length ? `, ${task.stages.length} stages reported` : ''}` : ''}
      </p>
      {earlier.length > 0 && (
        <div data-testid="release-check-history">
          <h4 className="text-slate-300">Earlier checks</h4>
          <ul className="space-y-0.5">
            {earlier.map((check) => (
              <li key={check.task_id} data-testid="release-check-history-item" data-status={check.status} className="text-slate-400">
                <span className={TONES[statusTone(check.status)]}>{check.status}</span>
                <span className="ml-2">{checkTime(check.started_at)}</span>
                {check.kind === 'project' && <span className="ml-2">({check.notebooks.length} notebooks)</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  )
}
