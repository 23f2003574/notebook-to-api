import { useEffect, useState } from 'react'

// Whole seconds since `active` became true (0 while inactive).
export function useElapsedSeconds(active) {
  const [seconds, setSeconds] = useState(0)
  useEffect(() => {
    if (!active) return undefined
    const started = Date.now()
    const tick = () => setSeconds(Math.floor((Date.now() - started) / 1000))
    const first = setTimeout(tick, 0) // clears a count left over from the previous run
    const timer = setInterval(tick, 1000)
    return () => {
      clearTimeout(first)
      clearInterval(timer)
    }
  }, [active])
  return active ? seconds : 0
}
