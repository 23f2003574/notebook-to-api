import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { TOUR_STEPS } from '../tourSteps'

const GAP = 12
const EDGE = 16

// Where the card goes: under the highlighted part, else above it, else over the bottom of the screen.
function cardPosition(rect, card, view) {
  if (!rect) return { left: (view.width - card.width) / 2, top: (view.height - card.height) / 2 }
  const left = Math.max(EDGE, Math.min(rect.left, view.width - card.width - EDGE))
  if (rect.bottom + GAP + card.height + EDGE <= view.height) return { left, top: rect.bottom + GAP }
  if (rect.top - GAP - card.height >= EDGE) return { left, top: rect.top - GAP - card.height }
  return { left, top: Math.max(EDGE, view.height - card.height - EDGE) }
}

// A short walk through the page: one part is highlighted at a time and the rest is dimmed and cannot be clicked.
// `onClose` is called once the person skips (button or Escape) or finishes it.
export default function Tour({ onClose, steps = TOUR_STEPS }) {
  const [index, setIndex] = useState(0)
  const [place, setPlace] = useState(null) // { rect, left, top }
  const card = useRef(null)
  const next = useRef(null)
  const step = steps[index]
  const last = index === steps.length - 1

  useLayoutEffect(() => {
    const target = step.target ? document.querySelector(`[data-tour="${step.target}"]`) : null
    target?.scrollIntoView?.({ block: 'center' })
    const measure = () => {
      const box = target?.getBoundingClientRect()
      const rect = box && { left: box.left, top: box.top, bottom: box.bottom, width: box.width, height: box.height }
      const size = { width: card.current?.offsetWidth ?? 0, height: card.current?.offsetHeight ?? 0 }
      const view = { width: document.documentElement.clientWidth, height: window.innerHeight }
      setPlace({ rect, ...cardPosition(rect, size, view) })
    }
    measure()
    window.addEventListener('resize', measure)
    window.addEventListener('scroll', measure, true)
    // The page moves by itself while lists are still loading.
    const watcher = window.ResizeObserver ? new ResizeObserver(measure) : null
    watcher?.observe(document.body)
    return () => {
      window.removeEventListener('resize', measure)
      window.removeEventListener('scroll', measure, true)
      watcher?.disconnect()
    }
  }, [step])

  useEffect(() => { next.current?.focus({ preventScroll: true }) }, [index])

  // Focus returns to where it was when the tour is over.
  useEffect(() => {
    const before = document.activeElement
    return () => { if (before instanceof HTMLElement && before.isConnected) before.focus({ preventScroll: true }) }
  }, [])

  const onKeyDown = (event) => {
    if (event.key === 'Escape') {
      event.stopPropagation()
      onClose()
    } else if (event.key === 'Tab') { // keep the focus in the card: the page behind it is covered
      const buttons = [...card.current.querySelectorAll('button')]
      const edge = event.shiftKey ? buttons[0] : buttons[buttons.length - 1]
      if (document.activeElement === edge) {
        event.preventDefault()
        ;(event.shiftKey ? buttons[buttons.length - 1] : buttons[0]).focus()
      }
    }
  }

  const rect = place?.rect
  return (
    <div className="fixed inset-0 z-50" data-testid="tour" onKeyDown={onKeyDown}>
      {rect ? (
        <div aria-hidden="true" className="absolute rounded-lg ring-2 ring-emerald-400 pointer-events-none"
          style={{ left: rect.left - 6, top: rect.top - 6, width: rect.width + 12, height: rect.height + 12, boxShadow: '0 0 0 200vmax rgb(2 6 23 / .75)' }} />
      ) : (
        <div aria-hidden="true" className="absolute inset-0" style={{ background: 'rgb(2 6 23 / .75)' }} />
      )}
      <div ref={card} role="dialog" aria-modal="true" aria-labelledby="tour-title" aria-describedby="tour-text"
        className="absolute rounded-lg border border-slate-500 bg-slate-900 p-5 shadow-2xl"
        style={{ width: 'min(24rem, calc(100vw - 2rem))', left: place?.left ?? EDGE, top: place?.top ?? EDGE }}>
        <h2 id="tour-title" className="text-lg font-semibold text-white">{step.title}</h2>
        <p id="tour-text" className="mt-2 text-sm text-slate-200">{step.text}</p>
        <div className="mt-4 flex items-center justify-between gap-3">
          {!last && (
            <button type="button" onClick={onClose} className="text-sm text-slate-300 underline hover:text-white">Skip tour</button>
          )}
          <span className="text-xs text-slate-300">{index + 1} of {steps.length}</span>
          <div className="flex gap-2">
            {index > 0 && (
              <button type="button" onClick={() => setIndex(index - 1)} className="rounded bg-slate-700 px-3 py-2 text-sm text-white hover:bg-slate-600">Back</button>
            )}
            <button ref={next} type="button" onClick={() => (last ? onClose() : setIndex(index + 1))}
              className="rounded bg-emerald-700 px-3 py-2 text-sm font-semibold text-white hover:bg-emerald-800">{last ? 'Done' : 'Next'}</button>
          </div>
        </div>
      </div>
    </div>
  )
}
