import { useEffect } from 'react'

const BASE = 'Notebook-to-API dashboard'

// The tab title carries the state a user waits on, so it is visible from another tab.
export function usePageTitle({ compiling, backendStatus }) {
  useEffect(() => {
    let prefix = ''
    if (compiling) prefix = 'Compiling… · '
    else if (backendStatus === 'unavailable') prefix = 'Backend unavailable · '
    document.title = prefix + BASE
    return () => { document.title = BASE }
  }, [compiling, backendStatus])
}
