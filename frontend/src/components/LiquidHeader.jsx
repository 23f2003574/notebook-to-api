import { useEffect, useRef, useState } from 'react'
import { createLiquidReveal } from '../liquidReveal'
import { drawRevealLayers } from '../revealLayers'

const wantsLessMotion = () => window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false

// Keeps the title and the buttons readable over either picture; the middle is left clear.
const SCRIM = 'linear-gradient(90deg, rgb(2 6 23 / .95) 0, rgb(2 6 23 / .93) 34%, transparent 52%, transparent 72%, rgb(2 6 23 / .93) 84%)'

// The page header, drawn as a notebook that the cursor tears open to show the API underneath. Purely decorative: without
// WebGL2, or with "reduce motion" set in the system, it is the plain header.
function LiquidHeader({ children }) {
  const surface = useRef(null)
  const canvas = useRef(null)
  const [active, setActive] = useState(false)

  useEffect(() => {
    if (!window.WebGL2RenderingContext || wantsLessMotion()) return undefined
    const reveal = createLiquidReveal(canvas.current, drawRevealLayers, { onLost: () => setActive(false) })
    if (!reveal) return undefined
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
  }, [])

  return (
    <header ref={surface} className="relative overflow-hidden border-b border-slate-700 bg-slate-900">
      <canvas ref={canvas} aria-hidden="true" data-testid="liquid-reveal" data-active={active}
        className={`pointer-events-none absolute inset-0 h-full w-full ${active ? '' : 'invisible'}`} />
      {active && (
        <div aria-hidden="true" className="pointer-events-none absolute inset-0" style={{ background: SCRIM }} />
      )}
      <div className="relative max-w-7xl mx-auto px-6 py-16">{children}</div>
    </header>
  )
}

export default LiquidHeader
