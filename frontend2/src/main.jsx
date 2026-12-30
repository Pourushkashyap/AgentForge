import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App.jsx'
import './index.css'

class ErrorBoundary extends React.Component {
  constructor(props) {
    super(props)
    this.state = { error: null }
  }

  static getDerivedStateFromError(error) {
    return { error }
  }

  componentDidCatch(error) {
    console.error('AgentForge UI crashed:', error)
  }

  render() {
    if (!this.state.error) return this.props.children
    return (
      <div className="flex h-full flex-col items-center justify-center gap-3 bg-steel p-8 text-center">
        <p className="font-display text-lg font-semibold">Something went wrong in the interface</p>
        <p className="max-h-32 max-w-xl overflow-auto whitespace-pre-wrap font-mono text-xs text-bad">{String(this.state.error?.message || this.state.error)}</p>
        <button className="rounded-xl bg-brand px-4 py-2 text-sm font-medium text-white"
          onClick={() => window.location.reload()}>Reload — your projects are saved on the server</button>
      </div>
    )
  }
}

ReactDOM.createRoot(document.getElementById('root')).render(
  <ErrorBoundary><App /></ErrorBoundary>
)
