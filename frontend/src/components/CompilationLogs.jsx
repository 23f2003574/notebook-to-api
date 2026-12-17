import { useEffect, useRef } from 'react'

export default function CompilationLogs({ logs }) {
  const box = useRef(null)
  // Follow the newest line, so a long compile does not need manual scrolling.
  useEffect(() => {
    if (box.current) box.current.scrollTop = box.current.scrollHeight
  }, [logs.length])
  return (
    <div ref={box} role="log" aria-live="polite" aria-label="Compilation logs" tabIndex={0}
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
  )
}
