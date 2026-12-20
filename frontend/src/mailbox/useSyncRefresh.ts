import { useEffect, useRef } from 'react'
import type { SyncStatus } from '../api'
import type { OpenThread } from './useOpenThread'
import type { ThreadRows } from './useThreadList'

/** How often a list still filling during a sync looks for new mail. */
export const FILL_EVERY_MS = 8000

/** Keeps the list up to date while the account syncs. */
export function useSyncRefresh(status: SyncStatus | undefined, open: OpenThread | null, rows: ThreadRows,
                               pageSize: number, refresh: () => void) {
  const { page, checked, threads } = rows

  // When a sync finishes, show what arrived.
  const lastState = useRef(status?.state)
  useEffect(() => {
    if (lastState.current === 'syncing' && status?.state !== 'syncing' && !open) refresh()
    lastState.current = status?.state
  }, [status?.state, open, refresh])

  // A long first sync indexes as it goes, but the list showed nothing until
  // it ended, under "Messages appear here as they arrive". While the first
  // page is still filling, look again every few seconds.
  const filling = status?.state === 'syncing' && !open && page === 0 && checked.size === 0 &&
                  threads.length < pageSize
  useEffect(() => {
    if (!filling) return
    const timer = setInterval(refresh, FILL_EVERY_MS)
    return () => clearInterval(timer)
  }, [filling, refresh])
}
