import { useEffect, useState } from 'react'
import { cancelReleaseCheck, getReleaseCheck, isFinished, startReleaseCheck, statusTone } from '../releaseChecks'

const TONES = {
  passed: 'text-emerald-300', warnings: 'text-amber-300', failed: 'text-red-300', skipped: 'text-slate-400', running: 'text-sky-300',
}
const POLL_MS = 1000

// Release acceptance for the uploaded notebook, run by the dashboard in the background: the same stages
// `notebook-to-api release-check` reports, shown as they finish, with a way to cancel. Give it key={notebook}, so a
// different notebook starts with a clean panel.
export default function ReleaseCheck({ notebook, pollMs = POLL_MS }) {
  const [task, setTask] = useState(null)
  const [live, setLive] = useState(true)
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(false)
  const taskId = task && !isFinished(task.status) ? task.task_id : null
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
      setTask(await startReleaseCheck(notebook, { live }))
    } catch (exc) {
      setError(exc.message)
    } finally {
      setBusy(false)
    }
  }

  async function cancel() {
    try {
      setTask(await cancelReleaseCheck(task.task_id))
    } catch (exc) {
      setError(exc.message)
    }
  }

  const running = Boolean(taskId)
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
      <div className="flex items-center gap-3">
        <label className="flex items-center gap-2 text-slate-300">
          <input type="checkbox" checked={live} disabled={running} onChange={(e) => setLive(e.target.checked)} />
          Run the compiled app (live checks)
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
    </section>
  )
}
