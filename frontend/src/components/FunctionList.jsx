import { useState } from 'react'

const FILTER_THRESHOLD = 6

export default function FunctionList({ functions }) {
  const [filter, setFilter] = useState('')
  if (!functions || functions.length === 0) {
    return <p className="text-slate-400 text-sm">No functions extracted yet</p>
  }

  const needle = filter.trim().toLowerCase()
  const shown = needle ? functions.filter((f) => String(f.name).toLowerCase().includes(needle)) : functions

  return (
    <div className="space-y-3">
      {functions.length >= FILTER_THRESHOLD && (
        <div>
          <label htmlFor="function-filter" className="sr-only">Filter functions</label>
          <input id="function-filter" type="search" value={filter} onChange={(e) => setFilter(e.target.value)}
            placeholder={`Filter ${functions.length} functions`}
            className="w-full px-2 py-1 rounded bg-slate-800 text-slate-100 text-sm border border-slate-600" />
          <p role="status" className="text-xs text-slate-400 mt-1">
            {needle ? `${shown.length} of ${functions.length} functions match` : ''}
          </p>
        </div>
      )}
      {needle && shown.length === 0 && <p className="text-slate-400 text-sm">No function matches “{filter}”</p>}
      {shown.map((func, idx) => (
        <div key={`${func.name}-${idx}`} className="bg-slate-700 p-4 rounded border border-slate-600">
          <div className="flex items-start justify-between mb-2">
            <code className="text-emerald-400 font-mono text-sm">{func.name}</code>
            <div className="flex items-center gap-2">
              <span className="text-xs bg-blue-600/30 text-blue-300 px-2 py-1 rounded">
                {func.type || 'function'}
              </span>

              {func.return_type && (
                <span className="text-xs bg-emerald-600/30 text-emerald-300 px-2 py-1 rounded">
                  {func.return_type}
                </span>
              )}
            </div>
          </div>
          {Array.isArray(func.args) && (
            <p className="text-xs text-slate-400">
              📥 Params:{' '}
              {func.args.length === 0
                ? 'none'
                : func.args
                    .map((arg) => {
                      const base = arg.type ? `${arg.name}: ${arg.type}` : arg.name
                      return arg.default !== null && arg.default !== undefined ? `${base} = ${JSON.stringify(arg.default)}` : base
                    })
                    .join(', ')}
            </p>
          )}
          {!Array.isArray(func.args) && func.params && (
            <p className="text-xs text-slate-400">
              📥 Params: {Array.isArray(func.params) ? func.params.join(', ') : JSON.stringify(func.params)}
            </p>
          )}
          {func.return_type && (
            <div className="mt-2 flex items-center gap-2">
              <span className="text-xs text-slate-400">
                📤 Returns:
              </span>

              <span className="text-xs bg-emerald-600/30 text-emerald-300 px-2 py-1 rounded">
                {func.return_type}
              </span>
            </div>
          )}
        </div>
      ))}
    </div>
  )
}