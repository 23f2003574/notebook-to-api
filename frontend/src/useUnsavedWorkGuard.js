import { useEffect } from 'react'

// While a compile is running, closing or reloading the tab abandons the response (and the build
// result the user is waiting for). Ask the browser to confirm in that window only.
export function useUnsavedWorkGuard(active) {
  useEffect(() => {
    if (!active) return undefined
    const handler = (event) => {
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', handler)
    return () => window.removeEventListener('beforeunload', handler)
  }, [active])
}
