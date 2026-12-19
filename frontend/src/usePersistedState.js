import { useEffect, useState } from 'react'

// useState that survives a reload of the tab (sessionStorage). Storage that is blocked or full is
// ignored: the value then simply lives in memory only.
export function usePersistedState(key, initial) {
  const [value, setValue] = useState(() => {
    try {
      const stored = window.sessionStorage.getItem(key)
      return stored === null ? initial : JSON.parse(stored)
    } catch {
      return initial
    }
  })
  useEffect(() => {
    try {
      window.sessionStorage.setItem(key, JSON.stringify(value))
    } catch {
      // not persisted
    }
  }, [key, value])
  return [value, setValue]
}
