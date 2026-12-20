import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import * as api from '../api'
import type { Thread, ThreadDetail } from '../api'
import { selectionOf } from './useListActions'
import type { ThreadRows } from './useThreadList'
import type { Place } from './useViewHistory'

export interface OpenThread { detail: ThreadDetail; row: Thread; index: number }

interface Options {
  aid: string
  view: string | null
  query: string
  rows: ThreadRows
  pageSize: number
  conversation: boolean
  fail: (e: unknown) => void
  refreshSidebar: () => void
}

/** The open conversation: opening one from the list, stepping to the next or
 *  previous one (across pages), and back to the list where it was left. */
export function useOpenThread({ aid, view, query, rows, pageSize, conversation, fail, refreshSidebar }: Options) {
  const { list, threads, page, setList, setPage, setCursor, load, toTopRef } = rows
  // The open conversation and its list row. Actions and j/k find the row by
  // its id: by position, a list refreshed under it (new mail on top) made e
  // archive the conversation above the one on screen.
  const [open, setOpen] = useState<OpenThread | null>(null)
  // Where the open conversation is in the list now (its last place if it left).
  const openAt = useMemo(() => {
    if (!open) return -1
    const i = threads.findIndex(t => t.thread_id === open.row.thread_id)
    return i >= 0 ? i : open.index
  }, [open, threads])

  // The list and an open conversation share one scrolling pane. Opening one
  // used to throw the list's place away: back on the list, it sat wherever the
  // cursor row happened to land. Keep the place; a new page or view starts at
  // the top.
  const pane = useRef<HTMLElement>(null)
  const listTop = useRef(0)
  const isOpen = open !== null
  useLayoutEffect(() => {
    if (!isOpen && pane.current) pane.current.scrollTop = listTop.current
  }, [isOpen])
  useLayoutEffect(() => {
    if (toTopRef.current && pane.current) pane.current.scrollTop = 0
    toTopRef.current = false
  }, [list, toTopRef])

  // A row's conversation, or its one message in the message view.
  const detailOf = useCallback((t: Thread) =>
    t.message_id ? api.getMessage(aid, t.message_id) : api.getThread(aid, t.thread_id), [aid])

  const openRef = useRef(open)
  useEffect(() => { openRef.current = open }, [open])

  const openThread = useCallback(async (index: number, source: Thread[] = threads) => {
    const t = source[index]
    if (!t) return
    try {
      const detail = await detailOf(t)
      // One history entry per visit to a conversation, so the browser's back
      // button returns to the list instead of leaving the app.
      if (history.state?.metomail !== 'thread') {
        history.pushState({ metomail: 'thread', aid, key: view, q: query } satisfies Place, '')
      }
      if (!openRef.current && pane.current) listTop.current = pane.current.scrollTop
      openRef.current = { detail, row: t, index }
      setOpen({ detail, row: t, index })
      setCursor(index)
      if (detail.tags.includes('unread')) {
        api.act(aid, 'read', selectionOf([t])).then(refreshSidebar).catch(() => {})
      }
    } catch (e) { fail(e) }
  }, [aid, view, query, threads, detailOf, fail, refreshSidebar, setCursor])

  // Close the conversation without touching history.
  const clearOpen = useCallback(() => {
    openRef.current = null
    setOpen(null)
  }, [])

  const closeThread = useCallback(() => {
    if (history.state?.metomail === 'thread') {
      history.back()  // the popstate handler (useViewHistory) closes the conversation
      return
    }
    clearOpen()
    load(query, page, true)
  }, [load, query, page, clearOpen])

  const navigate = useCallback(async (delta: number) => {
    if (!open) return
    const next = openAt + delta
    if (next >= 0 && next < threads.length) return openThread(next)
    const total = list?.total ?? 0
    const p = page + (delta > 0 ? 1 : -1)
    if (p < 0 || p * pageSize >= total) return
    const data = await api.listThreads(aid, query, p, pageSize, conversation)
    setList(data)
    setPage(p)
    openThread(delta > 0 ? 0 : data.threads.length - 1, data.threads)
  }, [open, openAt, threads, openThread, list, page, pageSize, aid, query, conversation, setList, setPage])

  return { open, setOpen, openAt, pane, detailOf, openThread, closeThread, clearOpen, navigate }
}
export type OpenThreadState = ReturnType<typeof useOpenThread>
