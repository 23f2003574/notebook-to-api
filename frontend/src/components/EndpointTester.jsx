import { describeExecution, TONE_CLASSES } from '../executionStatus'
import { useEffect, useRef, useState } from 'react'
import { requestSkeleton } from '../requestSkeleton'
import { appUrl } from '../dashboardApi'
import { requestApp, bodyToDisplay, RequestStopped } from '../appRequest'

export default function EndpointTester({
  endpoints = [],
  functions = []
}) {
  const [selectedEndpoint, setSelectedEndpoint] = useState('')
  const [searchTerm, setSearchTerm] = useState('')
  const [requestBody, setRequestBody] = useState(
    JSON.stringify(
      {
        example: "value"
      },
      null,
      2
    )
  )

  const [responseData, setResponseData] = useState(null)
  const [responseStatus, setResponseStatus] = useState(null)
  const [responseMeta, setResponseMeta] = useState(null)
  const [unavailable, setUnavailable] = useState(false)
  const [isRefreshing, setIsRefreshing] = useState(false)
  const [requestHistory, setRequestHistory] = useState([])
  const [exampleResponse, setExampleResponse] = useState(null)
  const [selectedFunction, setSelectedFunction] = useState(null)

  const filteredEndpoints = endpoints.filter(endpoint =>
    endpoint.toLowerCase().includes(searchTerm.toLowerCase())
  )
  const [isSending, setIsSending] = useState(false)
  const sendAbort = useRef(null)
  useEffect(() => () => sendAbort.current?.abort(), [])
  const execution = describeExecution({ httpStatus: responseStatus, data: responseData, unavailable })
  const [jsonError, setJsonError] = useState('')
  // Held in component state only (never written to browser storage) and sent as X-API-Key.
  const [apiKey, setApiKey] = useState('')
  const [authError, setAuthError] = useState('')

  const clearPlayground = () => {
    sendAbort.current?.abort()
    setSelectedFunction(null)
    setExampleResponse(null)
    setAuthError('')
    setUnavailable(false)
    setSearchTerm('')
    setCopyNote('')
    setSelectedEndpoint('')
    setRequestBody(
      JSON.stringify(
        {
          example: "value"
        },
        null,
        2
      )
    )

    setResponseData(null)
    setResponseStatus(null)
    setResponseMeta(null)
    setJsonError('')
    setRequestHistory([])
  }

  const downloadResponse = () => {
    if (!responseData) return

    const blob = new Blob(
      [JSON.stringify(responseData, null, 2)],
      { type: 'application/json' }
    )

    const url = URL.createObjectURL(blob)

    const link = document.createElement('a')
    link.href = url
    link.download = 'response.json'

    document.body.appendChild(link)
    link.click()
    document.body.removeChild(link)

    URL.revokeObjectURL(url)
  }

  const [copyNote, setCopyNote] = useState('')
  // Copies text and says whether the browser allowed it (it refuses on insecure pages or without permission).
  const copyText = async (text, what) => {
    try {
      await navigator.clipboard.writeText(text)
      setCopyNote(`Copied the ${what}.`)
    } catch {
      setCopyNote(`Could not copy the ${what}: the browser blocked clipboard access.`)
    }
  }

  const copyResponse = async () => {
    if (!responseData) return
    await copyText(JSON.stringify(responseData, null, 2), 'response')
  }

  const formatJson = () => {
    try {
      const parsed = JSON.parse(requestBody)

      setRequestBody(
        JSON.stringify(parsed, null, 2)
      )

      setJsonError('')
    } catch {
      setJsonError('Cannot format invalid JSON')
    }
  }

  const sendRequest = async () => {
    try {
      JSON.parse(requestBody)
      setJsonError('')
    } catch {
      setJsonError('Invalid JSON format')
      return
    }
    try {
      setIsSending(true)
      setAuthError('')
      // A new request starts from a clean slate: the previous response's status must never
      // sit beside this request's outcome.
      setResponseStatus(null)
      setResponseMeta(null)
      setUnavailable(false)
      const key = apiKey.trim()

      const controller = new AbortController()
      sendAbort.current = controller
      const response = await requestApp(
        appUrl(selectedEndpoint),
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            ...(key ? { 'X-API-Key': key } : {})
          },
          body: requestBody
        },
        { signal: controller.signal }
      )

      setResponseStatus(response.status)

      if (response.status === 401) {
        setAuthError(
          key
            ? 'Authentication failed (HTTP 401): the API key was rejected. Enter the key the app was started with (NOTEBOOK_API_KEY).'
            : 'Authentication required (HTTP 401): enter the API key the app was started with (NOTEBOOK_API_KEY) in the API Key field.'
        )
      }

      const data = bodyToDisplay(response.data, response.raw)

      setResponseData(data)

      setResponseMeta({
        timestamp: new Date().toLocaleTimeString(),
        // The reply's own length in bytes (UTF-8), not the characters of a re-serialised copy.
        size: new TextEncoder().encode(response.raw ?? JSON.stringify(data)).length
      })

      setRequestHistory(prev => [
        {
          endpoint: selectedEndpoint,
          status: response.status,
          timestamp: new Date().toLocaleTimeString()
        },
        ...prev
      ])
    } catch (error) {
      setUnavailable(true)
      setRequestHistory(prev => [{ endpoint: selectedEndpoint, status: null, timestamp: new Date().toLocaleTimeString() }, ...prev])
      setResponseData({
        error: error instanceof RequestStopped ? error.message : `Could not reach the application: ${error.message}`
      })
    } finally {
      sendAbort.current = null
      setIsSending(false)
    }
  }

  // Re-reads a submitted background task from the app (GET /tasks/{task_id}).
  const refreshTask = async () => {
    const taskId = responseData?.task_id
    if (typeof taskId !== 'string') return
    setIsRefreshing(true)
    try {
      const key = apiKey.trim()
      const response = await requestApp(appUrl('/tasks/' + encodeURIComponent(taskId)), {
        headers: key ? { 'X-API-Key': key } : {}
      })
      setResponseStatus(response.status)
      setUnavailable(false)
      // Only a real task record replaces the display; an error body (e.g. 404) is shown as one.
      const data = bodyToDisplay(response.data, response.raw)
      setResponseData(response.ok && response.data !== null ? { task_id: taskId, ...data } : data)
    } catch {
      setUnavailable(true)
    } finally {
      setIsRefreshing(false)
    }
  }

  const generateParameterSchema = () => {
    if (!selectedFunction) return {}

    const schema = {}

    selectedFunction.args?.forEach(arg => {
      schema[arg.name] = arg.type || "unknown"
    })

    return schema
  }

  const generateResponseSchema = () => {
    if (!selectedFunction) return {}

    return {
      result:
        selectedFunction.return_type ||
        "unknown"
    }
  }

  const copyParameterSchema = async () => {
    await copyText(JSON.stringify(generateParameterSchema(), null, 2), 'parameter schema')
  }

  return (
    <div className="bg-slate-800 rounded-lg border border-slate-700 p-6">
      <h2 className="text-xl font-semibold text-white mb-4">
        🧪 API Playground
      </h2>

      <p className="text-slate-400 mb-4">
        Test generated API endpoints directly from the dashboard.
      </p>
      <p aria-live="polite" className="text-xs text-slate-400 empty:hidden">{copyNote}</p>
      <div className="space-y-4">
        <div className="mb-4">
          <label htmlFor="endpoint-search" className="block text-slate-300 text-sm mb-2">
            🔍 Search Endpoint
          </label>

          <input
            id="endpoint-search"
            type="text"
            value={searchTerm}
            onChange={(e) => setSearchTerm(e.target.value)}
            placeholder="Search endpoints..."
            className="w-full bg-slate-900 border border-slate-700 rounded-lg px-3 py-2 text-white"
          />
        </div>

        <div>
          <label htmlFor="endpoint-select" className="block text-slate-300 text-sm mb-2">
            Select Endpoint
          </label>

          <select
            id="endpoint-select"
            value={selectedEndpoint}
            onChange={(e) => {
                  const endpoint = e.target.value

                  setSelectedEndpoint(endpoint)

                  const functionName = endpoint.replace('/', '')

                  const matchedFunction = functions.find(
                    f => f.name === functionName
                  )

                  setSelectedFunction(
                    matchedFunction || null
                  )

                  if (matchedFunction?.example_payload) {
                    setRequestBody(
                      JSON.stringify(
                        matchedFunction.example_payload,
                        null,
                        2
                      )
                    )
                  } else if (Array.isArray(matchedFunction?.args) && matchedFunction.args.length > 0) {
                    setRequestBody(JSON.stringify(requestSkeleton(matchedFunction.args), null, 2))
                  }

                  setExampleResponse(
                    matchedFunction?.example_response || null
                  )
                }}
            className="w-full bg-slate-900 border border-slate-700 rounded-lg px-3 py-2 text-white"
          >
            <option value="">
              Choose an endpoint...
            </option>

            {/* The chosen endpoint stays listed even when the search no longer matches it. */}
            {(selectedEndpoint && !filteredEndpoints.includes(selectedEndpoint) ? [selectedEndpoint, ...filteredEndpoints] : filteredEndpoints).map((endpoint) => (
              <option key={endpoint} value={endpoint}>
                {endpoint}
              </option>
            ))}
          </select>

          {filteredEndpoints.length === 0 && (
            <p className="text-yellow-400 text-sm mt-2">
              No matching endpoints found.
            </p>
          )}
        </div>
        {selectedEndpoint && (
          <>
            <div className="bg-slate-900 border border-slate-700 rounded-lg p-4">
              <p className="text-emerald-400 font-mono">
                Selected: {selectedEndpoint}
              </p>
            </div>

            {selectedFunction && (
              <div className="mt-4 bg-slate-900 border border-slate-700 rounded-lg p-4">
                <div className="mb-4 bg-slate-800 border border-slate-700 rounded-lg p-4">
                  <h3 className="text-slate-300 font-semibold mb-3">
                    📊 Endpoint Summary
                  </h3>

                  <div className="grid grid-cols-2 md:grid-cols-3 gap-3 text-sm">

                    <div className="bg-slate-900 rounded p-3">
                      <div className="text-slate-400">
                        Parameters
                      </div>

                      <div className="text-white font-semibold">
                        {selectedFunction.args?.length || 0}
                      </div>
                    </div>

                    <div className="bg-slate-900 rounded p-3">
                      <div className="text-slate-400">
                        Return Type
                      </div>

                      <div className="text-emerald-400 font-mono">
                        {selectedFunction.return_type || "None"}
                      </div>
                    </div>

                    <div className="bg-slate-900 rounded p-3">
                      <div className="text-slate-400">
                        Required
                      </div>

                      <div className="text-red-400 font-semibold">
                        {
                          selectedFunction.args?.filter(
                            arg =>
                              arg.default === null ||
                              arg.default === undefined
                          ).length || 0
                        }
                      </div>
                    </div>

                    <div className="bg-slate-900 rounded p-3">
                      <div className="text-slate-400">
                        Optional
                      </div>

                      <div className="text-blue-400 font-semibold">
                        {
                          selectedFunction.args?.filter(
                            arg =>
                              arg.default !== null &&
                              arg.default !== undefined
                          ).length || 0
                        }
                      </div>
                    </div>

                    <div className="bg-slate-900 rounded p-3">
                      <div className="text-slate-400">
                        Type Coverage
                      </div>

                      <div className="text-emerald-400 font-semibold">
                        {
                          selectedFunction.args?.filter(
                            arg => arg.type
                          ).length || 0
                        }
                        /
                        {selectedFunction.args?.length || 0}
                      </div>
                    </div>

                    <div className="bg-slate-900 rounded p-3">
                      <div className="text-slate-400">
                        Coverage %
                      </div>

                      <div className="text-yellow-400 font-semibold">
                        {
                          selectedFunction.args?.length
                            ? Math.round(
                                (
                                  selectedFunction.args.filter(
                                    arg => arg.type
                                  ).length /
                                  selectedFunction.args.length
                                ) * 100
                              )
                            : 100
                        }%
                      </div>
                    </div>

                  </div>
                </div>

                <div className="mb-4 bg-slate-800 border border-slate-700 rounded-lg p-4">
                  <div className="flex items-center justify-between mb-3">
                    <h3 className="text-slate-300 font-semibold">
                      📄 Parameter Schema
                    </h3>

                    <button
                      onClick={copyParameterSchema}
                      className="bg-slate-700 hover:bg-slate-600 text-white text-xs px-3 py-1 rounded"
                    >
                      📋 Copy Schema
                    </button>
                  </div>

                  <pre className="bg-slate-900 border border-slate-700 rounded-lg p-4 text-slate-300 text-sm overflow-auto">
                    {JSON.stringify(
                      generateParameterSchema(),
                      null,
                      2
                    )}
                  </pre>
                </div>

                <div className="mb-4 bg-slate-800 border border-slate-700 rounded-lg p-4">
                  <h3 className="text-slate-300 font-semibold mb-3">
                    📄 Response Schema
                  </h3>

                  <pre className="bg-slate-900 border border-slate-700 rounded-lg p-4 text-slate-300 text-sm overflow-auto">
                    {JSON.stringify(
                      generateResponseSchema(),
                      null,
                      2
                    )}
                  </pre>
                </div>

                <h3 className="text-slate-300 font-semibold mb-3">
                  📋 Type Information
                </h3>

                <div className="space-y-2">

                  <div>
                    <p className="text-slate-400 text-sm mb-2">
                      Parameters
                    </p>

                    {selectedFunction.args?.map((arg) => (
                      <div
                        key={arg.name}
                        className="flex justify-between text-sm"
                      >
                        <div className="flex flex-col">
                          <div className="flex items-center gap-2">

                            <span className="text-slate-300">
                              {arg.name}
                            </span>

                            {arg.default !== null &&
                            arg.default !== undefined ? (
                              <span className="text-xs bg-blue-600/30 text-blue-300 px-2 py-1 rounded">
                                optional
                              </span>
                            ) : (
                              <span className="text-xs bg-red-600/30 text-red-300 px-2 py-1 rounded">
                                required
                              </span>
                            )}

                          </div>

                          {arg.default !== null &&
                            arg.default !== undefined && (
                              <span className="text-xs text-yellow-400">
                                default = {String(arg.default)}
                              </span>
                          )}
                        </div>

                        <span className="text-blue-400 font-mono">
                          {arg.type || "unknown"}
                        </span>
                      </div>
                    ))}
                  </div>

                  <div className="pt-2 border-t border-slate-700">
                    <p className="text-slate-400 text-sm mb-1">
                      Return Type
                    </p>

                    <span className="text-emerald-400 font-mono">
                      {selectedFunction.return_type || "None"}
                    </span>
                  </div>

                </div>
              </div>
            )}

            {exampleResponse && (
              <div className="mt-4">
                <label className="block text-slate-300 text-sm mb-2">
                  Example Response
                </label>

                <pre className="bg-slate-900 border border-slate-700 rounded-lg p-4 text-slate-300 text-sm overflow-auto">
                  {JSON.stringify(
                    exampleResponse,
                    null,
                    2
                  )}
                </pre>
              </div>
            )}

            <div>
              <label htmlFor="endpoint-tester-api-key" className="block text-slate-300 text-sm mb-2">
                API Key (sent as X-API-Key)
              </label>
              <input
                id="endpoint-tester-api-key"
                type="password"
                autoComplete="off"
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
                placeholder="NOTEBOOK_API_KEY of the running app"
                className="w-full mb-4 bg-slate-900 border border-slate-700 rounded-lg p-3 text-white font-mono text-sm"
              />
              <label htmlFor="endpoint-request-body" className="block text-slate-300 text-sm mb-2">
                Request Body
              </label>
              <textarea
                id="endpoint-request-body"
                value={requestBody}
                onChange={(e) => setRequestBody(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && !isSending) {
                    e.preventDefault()
                    sendRequest()
                  }
                }}
                aria-keyshortcuts="Control+Enter Meta+Enter"
                rows={10}
                className="w-full bg-slate-900 border border-slate-700 rounded-lg p-3 text-white font-mono text-sm"
              />
              <div className="flex gap-2 mt-3">
                <button
                  onClick={formatJson}
                  className="bg-slate-700 hover:bg-slate-600 text-white px-3 py-2 rounded-lg text-sm"
                >
                  ✨ Format JSON
                </button>

                <button
                  onClick={clearPlayground}
                  className="bg-red-600 hover:bg-red-700 text-white px-3 py-2 rounded-lg text-sm"
                >
                  🗑 Clear
                </button>
              </div>
              {jsonError && (
                <p className="text-red-400 text-sm mt-2">
                  ❌ {jsonError}
                </p>
              )}
              {authError && (
                <p role="alert" className="text-red-400 text-sm mt-2">
                  🔒 {authError}
                </p>
              )}
              <button
                onClick={sendRequest}
                disabled={isSending}
                className="mt-4 bg-emerald-600 hover:bg-emerald-700 disabled:bg-slate-600 text-white px-4 py-2 rounded-lg"
              >
                {isSending ? 'Sending...' : 'Send Request'}
              </button>
              {isSending && (
                <button
                  onClick={() => sendAbort.current?.abort()}
                  className="mt-4 ml-2 bg-slate-700 hover:bg-slate-600 text-white px-4 py-2 rounded-lg"
                >
                  Cancel
                </button>
              )}

              {responseData && (
                <div className="mt-4">

                  {(responseStatus || unavailable) && (
                    <div className="mb-3 flex flex-wrap items-center gap-2">
                      <span
                        role="status"
                        className={`px-3 py-1 rounded-full text-sm font-semibold ${TONE_CLASSES[execution.tone]}`}
                      >
                        <span aria-hidden="true">{execution.icon}</span> {execution.label}
                        {responseStatus && !unavailable && <span className="ml-2 font-normal">HTTP {responseStatus}</span>}
                      </span>
                      {unavailable && responseData?.task_id && (
                        <span className="text-xs text-slate-400">Showing the last known state.</span>
                      )}
                      {typeof responseData?.task_id === 'string' && (
                        <button
                          onClick={refreshTask}
                          disabled={isRefreshing}
                          className="bg-slate-700 hover:bg-slate-600 text-white text-xs px-3 py-1 rounded"
                        >
                          {isRefreshing ? 'Refreshing...' : '🔄 Refresh task status'}
                        </button>
                      )}
                    </div>
                  )}

                  <div className="flex items-center justify-between mb-2">
                    <label className="block text-slate-300 text-sm">
                      Response
                    </label>

                  <div className="flex gap-2">
                    <button
                      onClick={copyResponse}
                      className="bg-slate-700 hover:bg-slate-600 text-white text-xs px-3 py-1 rounded"
                    >
                      📋 Copy Response
                    </button>

                    <button
                      onClick={downloadResponse}
                      className="bg-blue-600 hover:bg-blue-700 text-white text-xs px-3 py-1 rounded"
                    >
                      ⬇ Download JSON
                    </button>
                  </div>
                  </div>

                  {responseMeta && (
                    <div className="bg-slate-900 border border-slate-700 rounded-lg p-3 mb-3">
                      <div className="text-sm text-slate-300">
                        📏 Response Size: {responseMeta.size} bytes
                      </div>

                      <div className="text-sm text-slate-300 mt-1">
                        🕒 Received: {responseMeta.timestamp}
                      </div>
                    </div>
                  )}

                  <pre className="bg-slate-900 border border-slate-700 rounded-lg p-4 text-slate-300 text-sm overflow-auto">
                    {JSON.stringify(responseData, null, 2)}
                  </pre>
                </div>
              )}

              {requestHistory.length > 0 && (
                <div className="mt-6">
                  <h3 className="text-slate-300 font-semibold mb-3">
                    📜 Request History
                  </h3>

                  <div className="space-y-2">
                    {requestHistory.map((item, index) => (
                      <div
                        key={index}
                        className="bg-slate-900 border border-slate-700 rounded-lg px-3 py-2 flex justify-between items-center"
                      >
                        <span className="text-emerald-400 font-mono">
                          POST {item.endpoint}
                        </span>

                        <span className="text-xs text-slate-500">
                          {item.status ? `HTTP ${item.status}` : 'no response'} · {item.timestamp}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </>
        )}
      </div>
    </div>
  )
}