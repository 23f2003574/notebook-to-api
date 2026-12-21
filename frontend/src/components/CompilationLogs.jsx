import { useEffect, useRef, useState } from 'react'

export default function CompilationLogs({ logs, busy = false }) {
  const box = useRef(null)
  // Follow the newest line, so a long compile does not need manual scrolling.
  useEffect(() => {
    if (box.current) box.current.scrollTop = box.current.scrollHeight
  }, [logs.length])
  const [note, setNote] = useState('')
  const text = logs.join('\n')
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setNote('Logs copied')
    } catch {
      setNote('Could not copy the logs: the browser blocked clipboard access')
    }
  }
  const download = () => {
    const url = URL.createObjectURL(new Blob([text + '\n'], { type: 'text/plain' }))
    const link = document.createElement('a')
    link.href = url
    link.download = 'compilation.log'
    link.click()
    URL.revokeObjectURL(url)
  }
  return (
    <div>
    {logs.length > 0 && (
      <div className="flex items-center gap-2 mb-2 text-xs">
        <button type="button" onClick={copy} className="px-2 py-1 rounded bg-slate-700 text-slate-200">Copy logs</button>
        <button type="button" onClick={download} className="px-2 py-1 rounded bg-slate-700 text-slate-200">Download logs</button>
        <span role="status" className="text-slate-400">{note}</span>
      </div>
    )}
    <div ref={box} role="log" aria-live="polite" aria-busy={busy} aria-label="Compilation logs" tabIndex={0}
      className="bg-slate-900 rounded p-4 font-mono text-xs max-h-96 overflow-y-auto">
      {logs.length === 0 ? (
        <p className="text-slate-500">Logs appear here...</p>
      ) : (
        logs.map((log, idx) => (
          <div key={idx} className="text-slate-300 mb-2 break-words">
            {log}
          </div>
        ))
      )}
    </div>
    </div>
  )
}
