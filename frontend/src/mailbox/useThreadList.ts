import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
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

  // A refresh can put rows above the cursor's, and what e or # acts on must not
  // become another conversation by that: the cursor goes with its row.
  const cursorRow = useRef<string | undefined>(undefined)
  // The rows on screen by now, for what goes on after an answer.
  const rowsNow = useRef(threads)
  useLayoutEffect(() => {
    rowsNow.current = threads
    cursorRow.current = threads[cursor]?.thread_id
  }, [threads, cursor])

  // Answers can come late or out of turn: a sync that ended while a page was
  // being turned used to load the page before, and that came last. So what to
  // show is kept here. Each new page or search is a visit; an answer is shown if
  // its visit is still on, and if nothing asked for after it was there first.
  const at = useRef({ visit: 0, q: query, p: 0, asked: 0 })
  const onScreen = useRef<{ visit: number; q: string; p: number; asked: number } | null>(null)

  /** Loads the page again: on screen or, while another is on its way, that one. */
  const reload = useCallback(async () => {
    at.current.asked += 1
    const { visit, q, asked } = at.current
    let { p } = at.current
    const late = () => visit !== at.current.visit || asked < (onScreen.current?.asked ?? 0)
    setLoading(true)
    try {
      let emptied = false
      let data = await api.listThreads(aid, q, p, pageSize, conversation)
      if (!data.threads.length && p > 0) {
        // Everything on this page went (acted on here or elsewhere): show the last page.
        p = Math.max(0, Math.ceil(data.total / pageSize) - 1)
        data = await api.listThreads(aid, q, p, pageSize, conversation)
        emptied = true
      }
      if (late()) return
      const same = !emptied && onScreen.current?.visit === visit
      at.current.p = p
      onScreen.current = { visit, q, p, asked }
      if (!same) toTopRef.current = true
      setList(data)
      setPage(p)
      if (!same) setCursor(0)
      else {
        const now = data.threads.findIndex(t => t.thread_id === cursorRow.current)
        setCursor(c => now >= 0 ? now : Math.max(0, Math.min(c, data.threads.length - 1)))
      }
      // A refresh of the same page (after each sync) keeps what is still
      // listed selected: on a phone a selection is built tap by tap.
      const listed = new Set(data.threads.map(t => t.thread_id))
      setChecked(prev => same ? new Set([...prev].filter(id => listed.has(id))) : new Set())
      const ids = data.threads.map(t => t.thread_id).filter(id => /^[0-9a-f]{16}$/.test(id))
      const text = (found: Record<string, string>) => { if (onScreen.current?.asked === asked) setSnippets(found) }
      api.snippets(aid, ids).then(text).catch(() => text({}))
    } catch (e) {
      if (late()) return
      // A page that cannot be turned to: the one on screen stays.
      if (onScreen.current?.q === q) {
        at.current.p = onScreen.current.p
        onScreen.current.visit = visit
      }
      fail(e)
    } finally {
      if (asked === at.current.asked) setLoading(false)
    }
  }, [aid, pageSize, conversation, fail])

  /** Goes to a page of a search, and to its top. */
  const load = useCallback((q: string, p: number) => {
    Object.assign(at.current, { visit: at.current.visit + 1, q, p })
    return reload()
  }, [reload])

  /** Goes to a page that has been loaded already. */
  const show = useCallback((data: api.ThreadPage, p: number) => {
    Object.assign(at.current, { visit: at.current.visit + 1, p })
    onScreen.current = { ...at.current }
    setList(data)
    setPage(p)
  }, [])

  useEffect(() => { load(query, 0) }, [query, load])

  return { page, show, list, setList, loading, snippets, cursor, setCursor, checked, setChecked, threads,
           rowsNow, toTopRef, load, reload }
}
export type ThreadRows = ReturnType<typeof useThreadList>
