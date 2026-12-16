// A request to the compiled application that always settles: it times out, can be cancelled, and
// reports a reply whose body is not JSON (a proxy's 502 page, a 204, plain text) with its real HTTP
// status and raw text instead of a JSON parse error.
export const APP_REQUEST_TIMEOUT_MS = 30000
const RAW_BODY_LIMIT = 2000

export class RequestStopped extends Error {
  constructor(kind, message) {
    super(message)
    this.kind = kind // 'timeout' | 'cancelled'
  }
}

async function readBody(response) {
  if (typeof response.text !== 'function') {
    // Not a real fetch Response (an older caller or a test double): its own json() is all there is.
    try {
      return { data: await response.json(), raw: null }
    } catch {
      return { data: null, raw: '' }
    }
  }
  const raw = await response.text()
  try {
    return { data: raw === '' ? {} : JSON.parse(raw), raw }
  } catch {
    return { data: null, raw }
  }
}

export async function requestApp(url, init = {}, { signal, timeoutMs = APP_REQUEST_TIMEOUT_MS } = {}) {
  const controller = new AbortController()
  let timedOut = false
  const timer = setTimeout(() => {
    timedOut = true
    controller.abort()
  }, timeoutMs)
  const onAbort = () => controller.abort()
  if (signal) {
    if (signal.aborted) controller.abort()
    else signal.addEventListener('abort', onAbort, { once: true })
  }
  try {
    const response = await fetch(url, { ...init, signal: controller.signal })
    const { data, raw } = await readBody(response)
    return { status: response.status, ok: response.ok, data, raw }
  } catch (error) {
    if (timedOut) {
      throw new RequestStopped('timeout', `The request timed out after ${Math.round(timeoutMs / 1000)} seconds`)
    }
    if (controller.signal.aborted) throw new RequestStopped('cancelled', 'The request was cancelled')
    throw error
  } finally {
    clearTimeout(timer)
    if (signal) signal.removeEventListener('abort', onAbort)
  }
}

// What to show for a reply: its JSON body, or for anything else the raw text under the real status.
export function bodyToDisplay(data, raw) {
  if (data !== null) return data
  const text = raw || ''
  return { error: 'The response was not JSON', body: text.length > RAW_BODY_LIMIT ? text.slice(0, RAW_BODY_LIMIT) + '…' : text }
}
