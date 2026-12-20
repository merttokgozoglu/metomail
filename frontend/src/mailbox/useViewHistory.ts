import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'

export const DEFAULT_QUERY = 'tag:inbox'

/** What a browser history entry shows: a view (sidebar entry or search) of
 *  an account, and whether the phone's drawer is open over it. Back used to
 *  leave the app from any view, and from an open drawer. */
export interface Place { metomail: 'view' | 'thread'; aid: string; key: string | null; q: string; drawer?: boolean }
export function placeOf(state: unknown, aid: string): { key: string | null; q: string } {
  const s = state as Partial<Place> | null
  return s?.metomail && s.aid === aid && typeof s.q === 'string' ? { key: s.key ?? null, q: s.q }
                                                                 : { key: 'inbox', q: DEFAULT_QUERY }
}

interface Options {
  aid: string
  query: string
  setQuery: (q: string) => void
  view: string | null
  setView: (key: string | null) => void
  page: number
  load: (q: string, p: number, keepCursor?: boolean) => Promise<void>
  clearOpen: () => void
  refreshSidebar: () => void
}

/** Moving between views (sidebar entries and searches) and in and out of the
 *  phone's drawer, each with a browser history entry, so Back goes back
 *  through them instead of leaving the app. */
export function useViewHistory({ aid, query, setQuery, view, setView, page, load, clearOpen,
                                 refreshSidebar }: Options) {
  // The search box; a search being shown starts in it.
  const [search, setSearch] = useState(view === null ? query : '')
  const [drawer, setDrawer] = useState(false)

  // Show a view without touching history.
  const show = useCallback((key: string | null, q: string) => {
    setSearch(key === null ? q : '')
    clearOpen()
    setView(key)
    // The view already showing: setQuery would change nothing, so reload it
    // from the first page (what clicking it again means).
    if (q === query) { load(q, 0); refreshSidebar() }
    else setQuery(q)
  }, [query, load, refreshSidebar, clearOpen, setView, setQuery])

  // A view chosen in the drawer that is already showing: shown once Back has
  // taken the drawer's history entry away.
  const showAfterPop = useRef<{ key: string | null; q: string } | null>(null)

  useEffect(() => {
    const onPop = (e: PopStateEvent) => {
      const state = e.state as Partial<Place> | null
      const after = showAfterPop.current
      showAfterPop.current = null
      if (after) { setDrawer(false); show(after.key, after.q); return }
      // Back with the drawer open closes the drawer, and only that.
      if (drawer && !state?.drawer) { setDrawer(false); return }
      setDrawer(Boolean(state?.drawer))
      const to = placeOf(state, aid)
      if (to.q !== query || to.key !== view) { show(to.key, to.q); return }
      clearOpen()
      load(query, page, true)
    }
    window.addEventListener('popstate', onPop)
    return () => window.removeEventListener('popstate', onPop)
  }, [aid, drawer, view, query, page, load, show, clearOpen])

  const openDrawer = () => {
    history.pushState({ ...(history.state ?? {}), drawer: true }, '')
    setDrawer(true)
  }
  const closeDrawer = () => {
    if (history.state?.drawer) history.back()  // the popstate handler closes it
    else setDrawer(false)
  }

  // A view the user picked: one history entry each, so Back returns to the
  // view before. Picked in the drawer, it takes the drawer's entry.
  const goTo = (key: string | null, q: string) => {
    const same = key === view && q === query
    const place: Place = { metomail: 'view', aid, key, q }
    if (history.state?.drawer) {
      if (same) { showAfterPop.current = { key, q }; history.back(); return }
      history.replaceState(place, '')
      setDrawer(false)
    } else if (!same) {
      history.pushState(place, '')
    }
    show(key, q)
  }

  const submitSearch = (e: FormEvent) => {
    e.preventDefault()
    if (search.trim()) goTo(null, search.trim())
  }

  return { search, setSearch, drawer, openDrawer, closeDrawer, goTo, submitSearch }
}
