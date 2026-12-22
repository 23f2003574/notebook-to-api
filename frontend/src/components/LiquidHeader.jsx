import { useEffect, useRef, useState } from 'react'
import { createLiquidReveal } from '../liquidReveal'
import { drawRevealLayers } from '../revealLayers'

const MOTION_KEY = 'headerMotion' // "on" or "off" once the person has chosen; until then the system setting decides
const wantsLessMotion = () => window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false

function initialMotion() {
  try {
    const chosen = window.localStorage.getItem(MOTION_KEY)
    if (chosen) return chosen === 'on'
  } catch {
    // storage is blocked: the system setting decides
  }
  return !wantsLessMotion()
}

// Keeps the title and the buttons readable over either picture; the middle is left clear on a wide screen.
const SCRIM = 'linear-gradient(90deg, rgb(2 6 23 / .95) 0, rgb(2 6 23 / .93) 34%, transparent 52%, transparent 72%, rgb(2 6 23 / .93) 84%)'

// The page header, drawn as a notebook that the cursor tears open to show the API underneath. Purely decorative: without
// WebGL2 it is the plain header, and so it is with motion off (the system's "reduce motion" setting, or the button).
function LiquidHeader({ children }) {
  const surface = useRef(null)
  const canvas = useRef(null)
  const [active, setActive] = useState(false)
  const [motion, setMotion] = useState(initialMotion)
  const [supported, setSupported] = useState(() => Boolean(window.WebGL2RenderingContext))

  const toggleMotion = () => {
    const next = !motion
    setMotion(next)
    try {
      window.localStorage.setItem(MOTION_KEY, next ? 'on' : 'off')
    } catch {
      // kept for this page only
    }
  }

  useEffect(() => {
    if (!supported || !motion) return undefined
    const reveal = createLiquidReveal(canvas.current, drawRevealLayers, { onLost: () => setActive(false) })
    if (!reveal) {
      setSupported(false)
      return undefined
    }
    setActive(true)
    const header = surface.current
    const move = (event) => {
      const box = header.getBoundingClientRect()
      reveal.move((event.clientX - box.left) / box.width, (event.clientY - box.top) / box.height)
    }
    header.addEventListener('pointermove', move, { passive: true })
    header.addEventListener('pointerleave', reveal.leave)
    const watcher = new ResizeObserver(() => reveal.resize())
    watcher.observe(header)
    return () => {
      header.removeEventListener('pointermove', move)
      header.removeEventListener('pointerleave', reveal.leave)
      watcher.disconnect()
      reveal.destroy()
      setActive(false)
    }
  }, [motion, supported])

  return (
    <header ref={surface} className="relative overflow-hidden border-b border-slate-700 bg-slate-900">
      <canvas ref={canvas} aria-hidden="true" data-testid="liquid-reveal" data-active={active}
        className={`pointer-events-none absolute inset-0 h-full w-full ${active ? '' : 'invisible'}`} />
      {active && (
        <div aria-hidden="true" className="pointer-events-none absolute inset-0 max-lg:bg-slate-950/80">
          <div className="h-full max-lg:hidden" style={{ background: SCRIM }} />
        </div>
      )}
      <div className="relative max-w-7xl mx-auto px-6 py-16">{children}</div>
      {supported && (
        <button type="button" onClick={toggleMotion} aria-pressed={motion}
          className="absolute bottom-2 right-3 rounded bg-slate-900 px-2 py-1 text-xs text-slate-300 hover:text-white">
          Header motion: {motion ? 'on' : 'off'}
        </button>
      )}
    </header>
  )
}

export default LiquidHeader
