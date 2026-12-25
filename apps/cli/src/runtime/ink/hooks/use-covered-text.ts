import { useLayoutEffect } from 'react'

import type { FindCovered } from '../coverText.js'
import instances from '../instances.js'

/** Cover what `find` finds in everything this terminal draws; null covers nothing. */
export function useCoveredText(find: FindCovered | null): void {
  useLayoutEffect(() => {
    const ink = instances.get(process.stdout)
    ink?.setCovered(find)
    return () => ink?.setCovered(null)
  }, [find])
}
