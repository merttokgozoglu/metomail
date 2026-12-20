import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import * as api from '../api'

/** The page of the list on screen for a query: its rows and their snippets,
 *  the cursor (the row j/k move) and the checked rows. A new query starts at
 *  its first page. */
export function useThreadList(aid: string, query: string, pageSize: number, conversation: boolean,
                              fail: (e: unknown) => void) {
  const [page, setPage] = useState(0)
  const [list, setList] = useState<api.ThreadPage | null>(null)
  const [loading, setLoading] = useState(false)
  const [snippets, setSnippets] = useState<Record<string, string>>({})
  const [cursor, setCursor] = useState(0)
  const [checked, setChecked] = useState<Set<string>>(new Set())
  const threads = useMemo(() => list?.threads ?? [], [list])
  // A load that starts a page or view afresh sets this; useOpenThread then
  // scrolls the pane to the top.
  const toTopRef = useRef(false)

  const load = useCallback(async (q: string, p: number, keepCursor = false) => {
    setLoading(true)
    try {
      let data = await api.listThreads(aid, q, p, pageSize, conversation)
      if (!data.threads.length && p > 0) {
        // Everything on this page went (acted on here or elsewhere): show the last page.
        p = Math.max(0, Math.ceil(data.total / pageSize) - 1)
        data = await api.listThreads(aid, q, p, pageSize, conversation)
        keepCursor = false
      }
      if (!keepCursor) toTopRef.current = true
      setList(data)
      setPage(p)
      if (!keepCursor) setCursor(0)
      else setCursor(c => Math.max(0, Math.min(c, data.threads.length - 1)))
      // A refresh of the same page (after each sync) keeps what is still
      // listed selected: on a phone a selection is built tap by tap.
      const listed = new Set(data.threads.map(t => t.thread_id))
      setChecked(prev => keepCursor ? new Set([...prev].filter(id => listed.has(id))) : new Set())
      const ids = data.threads.map(t => t.thread_id).filter(id => /^[0-9a-f]{16}$/.test(id))
      api.snippets(aid, ids).then(setSnippets).catch(() => setSnippets({}))
    } catch (e) {
      fail(e)
    } finally {
      setLoading(false)
    }
  }, [aid, pageSize, conversation, fail])

  useEffect(() => { load(query, 0) }, [query, load])

  return { page, setPage, list, setList, loading, snippets, cursor, setCursor, checked, setChecked, threads,
           toTopRef, load }
}
export type ThreadRows = ReturnType<typeof useThreadList>
