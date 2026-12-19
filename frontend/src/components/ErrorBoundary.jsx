import { Component } from 'react'

// A render error in any panel used to blank the whole page (React unmounts the tree). This keeps the
// failure local, says what happened, and offers a reload instead of an empty screen.
export default class ErrorBoundary extends Component {
  constructor(props) {
    super(props)
    this.state = { error: null }
  }

  static getDerivedStateFromError(error) {
    return { error }
  }

  componentDidCatch(error, info) {
    console.error('Dashboard render error', error, info?.componentStack)
  }

  render() {
    const { error } = this.state
    if (!error) return this.props.children
    return (
      <div role="alert" className="max-w-xl mx-auto mt-16 p-6 rounded border border-red-500 bg-red-950/40 text-red-200">
        <h1 className="text-xl font-bold mb-2">Something went wrong</h1>
        <p className="text-sm mb-1">The dashboard hit an unexpected error and stopped rendering.</p>
        <p className="text-xs font-mono mb-4 break-words">{String(error?.message || error)}</p>
        <button type="button" onClick={() => window.location.reload()} className="bg-emerald-600 hover:bg-emerald-700 text-white text-sm px-3 py-1 rounded">
          Reload dashboard
        </button>
      </div>
    )
  }
}
