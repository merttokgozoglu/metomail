import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent } from 'react'
import * as api from './api'
import type { Account, Action, AllowedImages, Message, Preferences, ServerConfig, Sidebar as SidebarData,
              SidebarLabel, SyncStatus, Thread, ThreadDetail } from './api'
import { AccountForm } from './AccountForm'
import { ComposeDialog, type ComposeData } from './ComposeDialog'
import { LabelPicker } from './LabelPicker'
import { Settings, type SettingsTab } from './Settings'
import { Sidebar } from './Sidebar'
import { SyncBanner } from './SyncProgress'
import { ThreadList } from './ThreadList'
import { ThreadView } from './ThreadView'
import { useTheme } from './useTheme'
import { forwardBody, forwardSubject, quoteBody, replyRecipients, replySubject, takesText,
         usableMessageId } from './util'

const ACCOUNT_KEY = 'metomail-account'
const DEFAULT_QUERY = 'tag:inbox'
/** How often a list still filling during a sync looks for new mail. */
export const FILL_EVERY_MS = 8000

interface Toast { text: string; undo?: () => Promise<unknown> }

/** API selection for list rows: threads in conversation view, messages otherwise. */
function selectionOf(items: Thread[]): api.Selection {
  const messageIds = items.filter(t => t.message_id).map(t => t.message_id as string)
  const threadIds = items.filter(t => !t.message_id).map(t => t.thread_id)
  return { thread_ids: threadIds, message_ids: messageIds }
}

// What undoes an action, and how to announce it.
const UNDO: Partial<Record<Action, [Action, string | null]>> = {
  archive: ['inbox', 'archive'], trash: ['inbox', 'trash'], spam: ['not_spam', 'spam'],
  read: ['unread', null], unread: ['read', null], star: ['unstar', null], unstar: ['star', null],
}
const SOURCE_VIEWS = new Set(['inbox', 'archive', 'sent', 'drafts', 'spam', 'trash'])
const LEAVE_TO: Partial<Record<Action, string>> = { archive: 'archive', trash: 'trash', spam: 'spam' }

/** What undoes ``action`` taken in view ``source``: put the messages back in the
 *  folder they were taken from. That used to be the Inbox whatever the view, so
 *  undoing a trash in Archive or Sent filed the mail into the Inbox (product
 *  audit). Folder accounts use undoFromOrigins instead when the server reports
 *  where each message came from; this is the fallback, and Gmail's labels and
 *  searches keep the Inbox: where a message came from is not known there. */
export function undoFor(action: Action, source: string | null, folder: string | undefined,
                        account: { topology: string; roles: Record<string, string> }):
    { action: Action; folder?: string; source: string | null } | null {
  const now = action === 'move' ? (folder ? `folder:${folder}` : null) : (LEAVE_TO[action] ?? null)
  let from: string | null = null
  if (source?.startsWith('folder:')) from = source.slice('folder:'.length)
  else if (source && source !== 'inbox' && account.topology === 'folders') from = account.roles[source] ?? null
  if (from && (LEAVE_TO[action] || action === 'move')) return { action: 'move', folder: from, source: now }
  if (action === 'move' && source === 'inbox') return { action: 'inbox', source: now }
  const undo = UNDO[action]
  return undo ? { action: undo[0], source: undo[1] } : null
}
/** Undo for a folder account from what the server reports: each message goes
 *  back to the folder it was taken from, searches included. One step per origin,
 *  in batches the API accepts. */
export function undoFromOrigins(action: Action, folder: string | undefined, origins: api.Origin[]):
    { action: Action; folder?: string; source: string; message_ids: string[] }[] | null {
  const now = action === 'move' ? (folder ? `folder:${folder}` : null) : (LEAVE_TO[action] ?? null)
  if (!now || !origins.length) return null
  const steps: { action: Action; folder?: string; source: string; message_ids: string[] }[] = []
  for (const o of origins) {
    for (let i = 0; i < o.message_ids.length; i += 1000) {
      const message_ids = o.message_ids.slice(i, i + 1000)
      steps.push(o.role === 'inbox' ? { action: 'inbox', source: now, message_ids }
                                    : { action: 'move', folder: o.folder, source: now, message_ids })
    }
  }
  return steps
}
/** What a browser history entry shows: a view (sidebar entry or search) of
 *  an account, and whether the phone's drawer is open over it. Back used to
 *  leave the app from any view, and from an open drawer. */
export interface Place { metomail: 'view' | 'thread'; aid: string; key: string | null; q: string; drawer?: boolean }
export function placeOf(state: unknown, aid: string): { key: string | null; q: string } {
  const s = state as Partial<Place> | null
  return s?.metomail && s.aid === aid && typeof s.q === 'string' ? { key: s.key ?? null, q: s.q }
                                                                 : { key: 'inbox', q: DEFAULT_QUERY }
}

const DONE: Partial<Record<Action, string>> = {
  archive: 'Archived', trash: 'Moved to Trash', spam: 'Marked as spam', inbox: 'Moved to Inbox',
  not_spam: 'Not spam', delete_forever: 'Deleted forever', move: 'Moved',
}

export default function App({ onSignedOut }: { onSignedOut: () => void }) {
  const [accounts, setAccounts] = useState<Account[] | null>(null)
  const [currentId, setCurrentId] = useState<string | null>(() => localStorage.getItem(ACCOUNT_KEY))
  const [statuses, setStatuses] = useState<Record<string, SyncStatus>>({})
  const [config, setConfig] = useState<ServerConfig | null>(null)
  const [prefs, setPrefs] = useState<Preferences | null>(null)
  const [allowed, setAllowed] = useState<AllowedImages | null>(null)
  const [adding, setAdding] = useState(false)
  // Which Settings tab is open, if any.
  const [settingsTab, setSettingsTab] = useState<SettingsTab | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null)
  const { theme, cycleTheme } = useTheme()

  const reloadAccounts = useCallback(async () => {
    const list = await api.listAccounts()
    setAccounts(list)
    setStatuses(Object.fromEntries(list.map(a => [a.id, a.status])))
    return list
  }, [])

  useEffect(() => {
    reloadAccounts().catch(e => setError(e.message))
    api.serverConfig().then(setConfig).catch(() => {})
    api.getPreferences().then(setPrefs).catch(() => {})
    api.allowedImages().then(setAllowed).catch(() => {})
    return api.subscribeSync(s => setStatuses(prev => ({ ...prev, ...s })))
  }, [reloadAccounts])

  const current = useMemo(() => {
    if (!accounts?.length) return null
    return accounts.find(a => a.id === currentId) ?? accounts[0]
  }, [accounts, currentId])

  const switchAccount = useCallback((id: string) => {
    setCurrentId(id)
    localStorage.setItem(ACCOUNT_KEY, id)
  }, [])

  // Back from Google's consent page (the UI is on localhost): finish the sign-in.
  useEffect(() => {
    const returned = api.googleReturn(window.location)
    if (!returned) return
    window.history.replaceState(null, '', window.location.pathname)
    setNotice({ ok: true, text: 'Finishing Google sign-in…' })
    api.completeGoogleSignIn(returned)
      .then(async ({ account, created }) => {
        await reloadAccounts()
        switchAccount(account.id)
        setAdding(false)
        setNotice({ ok: true, text: created ? `Added ${account.email}` : `${account.email} signs in with Google` })
      })
      .catch(e => setNotice({ ok: false, text: e instanceof Error ? e.message : 'Google sign-in failed' }))
  }, [reloadAccounts, switchAccount])

  const noticeBanner = notice && (
    <div className={`app-notice ${notice.ok ? 'form-ok' : 'form-error'}`} role={notice.ok ? 'status' : 'alert'}>
      <div>{notice.text}</div>
      <button className="btn-icon" aria-label="Dismiss" onClick={() => setNotice(null)}>
        <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 18 }}>close</span>
      </button>
    </div>
  )

  if (accounts === null) {
    return <div className="login-page">{error ? <div className="login-error">{error}</div>
      : <span aria-hidden="true" className="material-icons-outlined spin" style={{ fontSize: 32 }}>sync</span>}</div>
  }

  const signOut = async () => { await api.logout(); onSignedOut() }
  const settings = settingsTab && (
    <Settings
      initialTab={settingsTab}
      accounts={accounts}
      config={config}
      prefs={prefs}
      onPrefs={setPrefs}
      onAccountsChanged={reloadAccounts}
      onAllowedChanged={() => api.allowedImages().then(setAllowed).catch(() => {})}
      onAddAccount={() => { setSettingsTab(null); setAdding(true) }}
      onSignOut={signOut}
      onClose={() => setSettingsTab(null)}
    />
  )

  if (!current || adding) {
    return (
      <>
      {noticeBanner}
      {!current && (
        // Before the first account there was no way to Settings or to sign out.
        <div className="first-run-actions">
          <button className="btn-icon" onClick={() => setSettingsTab('general')} title="Settings"
                  aria-label="Settings">
            <span aria-hidden="true" className="material-icons-outlined">settings</span>
          </button>
          {config?.auth_enabled && <button className="btn-secondary" onClick={signOut}>Sign out</button>}
        </div>
      )}
      <AccountForm
        first={!current}
        onCancel={current ? () => setAdding(false) : undefined}
        onCreated={async account => {
          await reloadAccounts()
          switchAccount(account.id)
          setAdding(false)
        }}
      />
      {!current && settings}
      </>
    )
  }

  return (
    <>
      {noticeBanner}
      <Mailbox
        key={current.id}
        account={current}
        accounts={accounts}
        statuses={statuses}
        config={config}
        prefs={prefs}
        allowed={allowed}
        theme={theme}
        onCycleTheme={cycleTheme}
        onSwitchAccount={switchAccount}
        onAddAccount={() => setAdding(true)}
        onOpenSettings={(tab = 'general') => setSettingsTab(tab)}
        onAllowedChanged={() => api.allowedImages().then(setAllowed).catch(() => {})}
      />
      {settings}
    </>
  )
}

interface MailboxProps {
  account: Account
  accounts: Account[]
  statuses: Record<string, SyncStatus>
  config: ServerConfig | null
  prefs: Preferences | null
  allowed: AllowedImages | null
  theme: string
  onCycleTheme: () => void
  onSwitchAccount: (id: string) => void
  onAddAccount: () => void
  onOpenSettings: (tab?: SettingsTab) => void
  onAllowedChanged: () => void
}

function Mailbox({ account, accounts, statuses, config, prefs, allowed, theme, onCycleTheme,
                   onSwitchAccount, onAddAccount, onOpenSettings, onAllowedChanged }: MailboxProps) {
  const aid = account.id
  const conversation = prefs?.conversation_view ?? true
  const pageSize = prefs?.page_size ?? 50

  // The view in the current history entry: a reload stays in it.
  const [start] = useState(() => placeOf(history.state, aid))
  const [query, setQuery] = useState(start.q)
  // The sidebar entry being viewed; tells the server which copies an action moves.
  const [view, setView] = useState<string | null>(start.key)
  const [search, setSearch] = useState(start.key === null ? start.q : '')
  const [page, setPage] = useState(0)
  const [list, setList] = useState<api.ThreadPage | null>(null)
  const [loading, setLoading] = useState(false)
  const [snippets, setSnippets] = useState<Record<string, string>>({})
  const [cursor, setCursor] = useState(0)
  const [checked, setChecked] = useState<Set<string>>(new Set())
  // The open conversation and its list row. Actions and j/k find the row by
  // its id: by position, a list refreshed under it (new mail on top) made e
  // archive the conversation above the one on screen.
  const [open, setOpen] = useState<{ detail: ThreadDetail; row: Thread; index: number } | null>(null)
  const [sidebar, setSidebar] = useState<SidebarData | null>(null)
  const [compose, setCompose] = useState<ComposeData | null>(null)
  const [toast, setToast] = useState<Toast | null>(null)
  const [labelMenu, setLabelMenu] = useState<{ label: SidebarLabel; x: number; y: number } | null>(null)
  // The rows labels go to. Thread ids alone failed in the message view, where
  // a row is one message ("Invalid thread id").
  const [picker, setPicker] = useState<{ x: number; y: number; items: Thread[] } | null>(null)
  const [help, setHelp] = useState(false)
  const [drawer, setDrawer] = useState(false)
  const searchRef = useRef<HTMLInputElement>(null)
  const toastTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const status = statuses[aid]
  const canSend = !!account.smtp
  const threads = useMemo(() => list?.threads ?? [], [list])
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
  const toTop = useRef(false)
  const isOpen = open !== null
  useLayoutEffect(() => {
    if (!isOpen && pane.current) pane.current.scrollTop = listTop.current
  }, [isOpen])
  useLayoutEffect(() => {
    if (toTop.current && pane.current) pane.current.scrollTop = 0
    toTop.current = false
  }, [list])

  const notify = useCallback((t: Toast) => {
    setToast(t)
    if (toastTimer.current) clearTimeout(toastTimer.current)
    toastTimer.current = setTimeout(() => setToast(null), 7000)
  }, [])
  const fail = useCallback((e: unknown) => notify({ text: e instanceof Error ? e.message : String(e) }),
                           [notify])

  const refreshSidebar = useCallback(() => {
    api.sidebar(aid).then(setSidebar).catch(() => {})
  }, [aid])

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
      if (!keepCursor) toTop.current = true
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

  const refresh = useCallback(() => {
    load(query, page, true)
    refreshSidebar()
  }, [load, query, page, refreshSidebar])

  useEffect(() => { load(query, 0) }, [query, load])
  useEffect(() => { refreshSidebar() }, [refreshSidebar])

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
  }, [aid, view, query, threads, detailOf, fail, refreshSidebar])

  const closeThread = useCallback(() => {
    if (history.state?.metomail === 'thread') {
      history.back()  // the popstate handler below closes the conversation
      return
    }
    openRef.current = null
    setOpen(null)
    load(query, page, true)
  }, [load, query, page])

  // Show a view without touching history.
  const show = useCallback((key: string | null, q: string) => {
    setSearch(key === null ? q : '')
    openRef.current = null
    setOpen(null)
    setView(key)
    // The view already showing: setQuery would change nothing, so reload it
    // from the first page (what clicking it again means).
    if (q === query) { load(q, 0); refreshSidebar() }
    else setQuery(q)
  }, [query, load, refreshSidebar])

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
      openRef.current = null
      setOpen(null)
      load(query, page, true)
    }
    window.addEventListener('popstate', onPop)
    return () => window.removeEventListener('popstate', onPop)
  }, [aid, drawer, view, query, page, load, show])

  const openDrawer = () => {
    history.pushState({ ...(history.state ?? {}), drawer: true }, '')
    setDrawer(true)
  }
  const closeDrawer = () => {
    if (history.state?.drawer) history.back()  // the popstate handler closes it
    else setDrawer(false)
  }

  const targets = useCallback((): Thread[] => {
    if (open) return [threads.find(t => t.thread_id === open.row.thread_id) ?? open.row]
    if (checked.size) return threads.filter(t => checked.has(t.thread_id))
    return threads[cursor] ? [threads[cursor]] : []
  }, [open, threads, checked, cursor])

  const perform = useCallback(async (action: Action, items: Thread[] = targets(), folder?: string) => {
    if (!items.length) return
    if (action === 'delete_forever' &&
        !confirm(`Delete ${items.length} conversation(s) forever? This cannot be undone.`)) return
    const sel = selectionOf(items)
    const source = view && (SOURCE_VIEWS.has(view) || view.startsWith('folder:')) ? view : null
    let outcome: api.ActOutcome
    try {
      outcome = await api.act(aid, action, sel, folder, source)
    } catch (e) { return fail(e) }
    if (outcome.skipped) {
      const many = outcome.skipped > 1
      notify({ text: `${outcome.skipped} message${many ? 's are' : ' is'} in more than one folder ` +
                     `and ${many ? 'were' : 'was'} left alone. Open the folder to act on one copy.` })
      if (!outcome.messages) return
    }
    const leaves = ['archive', 'trash', 'spam', 'inbox', 'not_spam', 'delete_forever', 'move']
                     .includes(action)
    const gone = new Set(items.map(t => t.thread_id))
    const remaining = threads.filter(t => !gone.has(t.thread_id))
    if (leaves && open) {
      // Gmail behaviour: after acting on an open conversation, show the next one.
      setList(l => l ? { ...l, threads: remaining, total: Math.max(0, l.total - items.length) } : l)
      if (remaining[openAt]) openThread(openAt, remaining)
      else { openRef.current = null; setOpen(null) }
    } else if (leaves) {
      setList(l => l ? { ...l, threads: l.threads.filter(t => !gone.has(t.thread_id)),
                         total: Math.max(0, l.total - items.length) } : l)
      setChecked(new Set())
    } else if (open) {
      const row = open.row
      detailOf(row).then(d => setOpen(o => o && o.row.thread_id === row.thread_id ? { ...o, detail: d } : o))
        .catch(() => {})
    }
    // Refill the page from the server. Only taking the rows out left the page
    // short, and the next page then started past the conversations that had
    // moved up into this one: they were never shown.
    load(query, page, true)
    refreshSidebar()
    const steps = account.topology === 'folders' && outcome.origins?.length
      ? undoFromOrigins(action, folder, outcome.origins) : null
    const undoIt = steps ? null : undoFor(action, source, folder, account)
    const undoAct = steps
      ? async () => {
          for (const s of steps) {
            await api.act(aid, s.action, { thread_ids: [], message_ids: s.message_ids }, s.folder, s.source)
          }
        }
      : undoIt && (() => api.act(aid, undoIt.action, sel, undoIt.folder, undoIt.source))
    if (DONE[action]) {
      notify({ text: `${DONE[action]}: ${outcome.messages} message${outcome.messages === 1 ? '' : 's'}`,
               undo: undoAct ? async () => { await undoAct(); refresh() } : undefined })
    }
  }, [aid, account, view, targets, open, openAt, threads, openThread, detailOf, load, query, page,
      refreshSidebar, notify, fail, refresh])

  const toggleStar = (items: Thread[] = targets()) => {
    const starred = items.every(t => t.tags.includes('flagged'))
    perform(starred ? 'unstar' : 'star', items)
  }

  // One message is written at a time. Opening a reply or forward over an open
  // one used to hand it the new data (mixing the two), and replacing it
  // instead raced with a send in flight and with its draft (round-5
  // reviews). The open one stays; the user sends or closes it first, and
  // closing keeps its draft.
  const composeOpen = useRef(false)
  useEffect(() => { composeOpen.current = compose !== null }, [compose])
  // Each opening gets a number: a reply still loading its References is
  // dropped when anything else was opened meanwhile.
  const composeSeq = useRef(0)
  const composeBusy = useCallback(() => {
    if (!composeOpen.current) return false
    notify({ text: 'Send or close the message you are writing first (closing keeps its draft)' })
    return true
  }, [notify])
  const showCompose = useCallback((data: ComposeData, seq: number) => {
    composeOpen.current = true
    setCompose({ ...data, seq })
  }, [])
  const openCompose = useCallback((data: ComposeData) => {
    if (composeBusy()) return
    showCompose(data, ++composeSeq.current)
  }, [composeBusy, showCompose])
  const closeCompose = useCallback(() => {
    composeOpen.current = false
    setCompose(null)
  }, [])

  const reply = useCallback(async (msg: Message, all: boolean) => {
    if (composeBusy()) return
    const ticket = ++composeSeq.current
    const { to, cc } = replyRecipients(msg, account.email, all)
    // Messages without a usable Message-ID get notmuch's synthetic id, which
    // is not an RFC 5322 msg-id and cannot go into In-Reply-To; nor can one
    // with nothing on a side of its "@" (sending refused the reply).
    const threading = usableMessageId(msg.id)
    // The parent's own References and its id, so every client threads the
    // reply; the id alone if the server cannot say.
    const references = threading
      ? await api.replyReferences(aid, msg.id).catch(() => '') || `<${msg.id}>`
      : undefined
    if (composeSeq.current !== ticket || composeBusy()) return
    showCompose({
      mode: all ? 'reply-all' : 'reply',
      to: to.join(', '),
      cc: cc.join(', '),
      subject: replySubject(msg.subject),
      body: quoteBody(msg.from, msg.date, msg.body_text),
      in_reply_to: threading ? `<${msg.id}>` : undefined,
      references,
      original: msg.id,
    }, ticket)
  }, [aid, account.email, composeBusy, showCompose])

  const forward = useCallback((msg: Message) => {
    openCompose({
      mode: 'forward',
      subject: forwardSubject(msg.subject),
      body: forwardBody(msg.from, msg.date, msg.subject, msg.to, msg.body_text),
      forwardFrom: msg.has_attachment ? msg.id : undefined,
      original: msg.id,
    })
  }, [openCompose])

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
  }, [open, openAt, threads, openThread, list, page, pageSize, aid, query, conversation])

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

  // Keyboard shortcuts, Gmail style.
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement
      if (takesText(el)) return
      if (compose || picker || labelMenu || e.ctrlKey || e.metaKey || e.altKey) return
      const k = e.key
      const handled = () => e.preventDefault()
      if (help) {
        // The shortcut list is open: only its own keys, nothing behind it.
        if (k === '?' || k === 'Escape') { handled(); setHelp(false) }
        return
      }
      // Another dialog (Settings) is open over the mailbox: its keys are its own.
      if (document.querySelector('[role="dialog"]')) return
      // Enter and Space on a focused button, link or checkbox belong to that control.
      if ((k === 'Enter' || k === ' ') &&
          el.closest('button, a, summary, input, [role="button"], [role="tab"], [role="link"]')) return
      if (k === '?') { handled(); setHelp(true); return }
      if (k === '/') { handled(); searchRef.current?.focus(); return }
      if (k === 'c' && canSend) { handled(); openCompose({ mode: 'compose' }); return }
      if (k === 'e') { handled(); perform('archive'); return }
      if (k === '#') { handled(); perform('trash'); return }
      if (k === '!') { handled(); perform('spam'); return }
      if (k === 's') { handled(); toggleStar(); return }
      if (k === 'I') { handled(); perform('read'); return }
      if (k === 'U') { handled(); perform('unread'); return }
      if (k === 'l') {
        handled()
        const items = targets()
        if (items.length) setPicker({ x: window.innerWidth / 2 - 140, y: 120, items })
        return
      }
      if (open) {
        const last = open.detail.messages[open.detail.messages.length - 1]
        if (k === 'u' || k === 'Escape') { handled(); closeThread() }
        else if (k === 'j' || k === 'ArrowRight') { handled(); navigate(1) }
        else if (k === 'k' || k === 'ArrowLeft') { handled(); navigate(-1) }
        else if (k === 'r' && canSend && last) { handled(); reply(last, false) }
        else if (k === 'a' && canSend && last) { handled(); reply(last, true) }
        else if (k === 'f' && canSend && last) { handled(); forward(last) }
        return
      }
      if (k === 'j' || k === 'ArrowDown') { handled(); setCursor(i => Math.min(i + 1, threads.length - 1)) }
      else if (k === 'k' || k === 'ArrowUp') { handled(); setCursor(i => Math.max(i - 1, 0)) }
      else if (k === 'o' || k === 'Enter') { handled(); openThread(cursor) }
      else if (k === 'x' && threads[cursor]) {
        handled()
        const id = threads[cursor].thread_id
        setChecked(s => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n })
      }
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  })

  const total = list?.total ?? 0
  const from = page * pageSize + 1
  const to = Math.min((page + 1) * pageSize, total)
  const allChecked = threads.length > 0 && threads.every(t => checked.has(t.thread_id))
  const inTrash = query === 'tag:deleted'
  const inSpam = query === 'tag:spam'
  const selectedThreads = threads.filter(t => checked.has(t.thread_id))
  const selectedInInbox = selectedThreads.some(t => t.tags.includes('inbox'))
  const selectedOutside = selectedThreads.some(t => !t.tags.includes('inbox'))
  const hiddenLabels = new Set((sidebar?.labels ?? []).filter(l => l.message_visibility === 'hide')
                                                       .map(l => l.name))
  const labelNames = (sidebar?.labels ?? []).map(l => l.name)
  const folderNames = account.topology === 'folders'
    ? [...Object.values(account.roles), ...(sidebar?.folders ?? []).map(f => f.name)]
    : []

  return (
    <div className="app">
      <header className="header">
        <button className="btn-icon menu-btn" onClick={drawer ? closeDrawer : openDrawer}
                aria-label="Mailboxes" aria-expanded={drawer}>
          <span aria-hidden="true" className="material-icons-outlined">menu</span>
        </button>
        <div className="logo">
          <span aria-hidden="true" className="logo-icon material-icons-outlined">mail</span>
          metomail
        </div>
        <form className="search-box" onSubmit={submitSearch} role="search">
          <span aria-hidden="true" className="search-icon material-icons-outlined">search</span>
          <input ref={searchRef} type="search" value={search} onChange={e => setSearch(e.target.value)}
                 placeholder="Search mail — from: to: subject: is:unread has:attachment larger:5M newer_than:7d"
                 aria-label="Search mail" />
          <span className="search-shortcut">/</span>
        </form>
        <div className="header-actions">
          <button className="btn-icon" onClick={() => setHelp(true)} title="Keyboard shortcuts (?)">
            <span aria-hidden="true" className="material-icons-outlined">keyboard</span>
          </button>
          <button className="btn-icon" onClick={onCycleTheme} title={`Theme: ${theme}`}>
            <span aria-hidden="true" className="material-icons-outlined">
              {theme === 'dark' ? 'dark_mode' : theme === 'light' ? 'light_mode' : 'brightness_auto'}
            </span>
          </button>
          <button className="btn-icon" onClick={() => onOpenSettings()} title="Settings">
            <span aria-hidden="true" className="material-icons-outlined">settings</span>
          </button>
          <button className={`btn ${status?.state === 'syncing' ? 'syncing' : ''}`}
                  onClick={() => api.syncAccount(aid).catch(fail)} title="Sync now">
            <span aria-hidden="true" className={`material-icons-outlined ${status?.state === 'syncing' ? 'spin' : ''}`}
                  style={{ fontSize: 18 }}>sync</span>
            {status?.state === 'syncing' ? 'Syncing…' : 'Sync'}
          </button>
        </div>
      </header>

      <SyncBanner status={status} account={account} hasMail={total > 0 || query !== DEFAULT_QUERY}
                  onFix={() => onOpenSettings('accounts')} />

      <div className={`main ${drawer ? 'drawer-open' : ''}`}>
        {drawer && <div className="drawer-backdrop" onClick={closeDrawer} />}
        <Sidebar
          accounts={accounts} current={account} statuses={statuses} data={sidebar}
          activeQuery={query} canCompose={canSend}
          onCompose={() => { closeDrawer(); openCompose({ mode: 'compose' }) }}
          onSetUpSending={() => { closeDrawer(); onOpenSettings('accounts') }}
          onSwitchAccount={onSwitchAccount} onAddAccount={onAddAccount}
          onOpen={goTo}
          onLabelMenu={(label, x, y) => setLabelMenu({ label, x, y })}
        />

        <main className="thread-list-container" ref={pane}>
          {open ? (
            <ThreadView
              key={open.row.thread_id}
              account={account}
              thread={open.detail}
              allowed={allowed}
              translation={config?.translation.enabled ? prefs : null}
              position={page * pageSize + openAt + 1}
              total={total}
              onBack={closeThread}
              onPrev={() => navigate(-1)}
              onNext={() => navigate(1)}
              onAction={a => perform(a)}
              canMoveToInbox={view !== 'sent' && view !== 'drafts'}
              onStar={() => toggleStar()}
              onLabels={(x, y) => setPicker({ x, y, items: targets() })}
              onMove={folderNames.length ? f => perform('move', targets(), f) : undefined}
              folders={folderNames}
              onReply={canSend ? m => reply(m, false) : undefined}
              onReplyAll={canSend ? m => reply(m, true) : undefined}
              onForward={canSend ? forward : undefined}
              onAllowedChanged={onAllowedChanged}
              hiddenLabels={hiddenLabels}
            />
          ) : (
            <>
              <div className={`thread-list-toolbar ${checked.size ? 'selecting' : ''}`}>
                <div className="toolbar-actions">
                  {checked.size > 0 && (
                    // Phones only (styles.css): their rows have no checkboxes to clear.
                    <button className="btn-icon clear-selection" title="Clear selection"
                            aria-label="Clear selection" onClick={() => setChecked(new Set())}>
                      <span aria-hidden="true" className="material-icons-outlined">close</span>
                    </button>
                  )}
                  <input type="checkbox" className="select-all" checked={allChecked}
                         aria-label="Select all"
                         onChange={() => setChecked(allChecked ? new Set()
                                                               : new Set(threads.map(t => t.thread_id)))} />
                  {checked.size === 0 ? (
                    <button className="btn-icon" title="Refresh" onClick={refresh}>
                      <span aria-hidden="true" className="material-icons-outlined">refresh</span>
                    </button>
                  ) : (
                    <>
                      {/* As in the conversation view: Archive for what is in the Inbox, Move
                          to Inbox for the rest. Archive used to be the only choice, and in
                          Archive or a search it did nothing to mail outside the Inbox. Not in
                          Sent or Drafts: it would move your own mail out of them. */}
                      {!inTrash && !inSpam && selectedInInbox &&
                        <ToolButton icon="archive" title="Archive (e)" onClick={() => perform('archive')} />}
                      {!inTrash && !inSpam && selectedOutside && view !== 'sent' && view !== 'drafts' &&
                        <ToolButton icon="move_to_inbox" title="Move to Inbox" onClick={() => perform('inbox')} />}
                      {inTrash && <ToolButton icon="restore_from_trash" title="Restore to Inbox" onClick={() => perform('inbox')} />}
                      {inSpam && <ToolButton icon="report_off" title="Not spam" onClick={() => perform('not_spam')} />}
                      {!inSpam && <ToolButton icon="report" title="Report spam (!)" onClick={() => perform('spam')} />}
                      {inTrash
                        ? <ToolButton icon="delete_forever" title="Delete forever" onClick={() => perform('delete_forever')} />
                        : <ToolButton icon="delete" title="Delete (#)" onClick={() => perform('trash')} />}
                      <ToolButton icon="drafts" title="Mark as read" onClick={() => perform('read')} />
                      <ToolButton icon="mark_email_unread" title="Mark as unread" onClick={() => perform('unread')} />
                      <ToolButton icon="label" title="Labels (l)"
                                  onClick={e => setPicker({ x: e.clientX, y: e.clientY + 12, items: targets() })} />
                      <span className="selection-count">{checked.size} selected</span>
                    </>
                  )}
                </div>
                <div className="toolbar-spacer" />
                {total > 0 && (
                  <div className="toolbar-pagination">
                    <span className="page-info">
                      {from.toLocaleString()}–{to.toLocaleString()} of {list?.total_is_exact ? '' : 'about '}
                      {total.toLocaleString()}{list?.truncated ? '+' : ''}
                    </span>
                    <button className="btn-icon" disabled={page === 0} onClick={() => load(query, page - 1)} title="Newer">
                      <span aria-hidden="true" className="material-icons-outlined">chevron_left</span>
                    </button>
                    <button className="btn-icon" disabled={to >= total} onClick={() => load(query, page + 1)} title="Older">
                      <span aria-hidden="true" className="material-icons-outlined">chevron_right</span>
                    </button>
                  </div>
                )}
              </div>
              {list?.ignored.length ? (
                <div className="search-note">
                  Ignored operators metomail cannot search locally: {list.ignored.join(', ')}
                </div>
              ) : null}
              {loading && !list ? (
                <div className="loading">Loading…</div>
              ) : threads.length === 0 ? (
                <EmptyState query={query} syncing={status?.state === 'syncing'} />
              ) : (
                <ThreadList
                  threads={threads} cursor={cursor} checked={checked} snippets={snippets}
                  hiddenLabels={hiddenLabels}
                  onOpen={i => openThread(i)}
                  onCursor={setCursor}
                  onCheck={(id, on) => setChecked(s => { const n = new Set(s); if (on) n.add(id); else n.delete(id); return n })}
                  onStar={t => toggleStar([t])}
                />
              )}
            </>
          )}
        </main>
      </div>

      {toast && (
        <div className="undo-toast" role="status">
          <span>{toast.text}</span>
          {toast.undo && (
            <button className="undo-btn" onClick={async () => { setToast(null); await toast.undo?.().catch(fail) }}>
              Undo
            </button>
          )}
          <button className="undo-close" onClick={() => setToast(null)} aria-label="Dismiss">
            <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 16 }}>close</span>
          </button>
        </div>
      )}

      {labelMenu && (
        <LabelMenu account={aid} menu={labelMenu} onClose={() => setLabelMenu(null)}
                   onChanged={() => { setLabelMenu(null); refreshSidebar(); refresh() }} onError={fail} />
      )}

      {picker && (
        <LabelPicker
          x={picker.x} y={picker.y} labels={labelNames}
          localOnly={account.topology !== 'allmail' || !account.gmail_labels}
          applied={new Set(picker.items.flatMap(t => t.tags))}
          onApply={async (add, remove) => {
            setPicker(null)
            try {
              await api.applyLabels(aid, selectionOf(picker.items), add, remove)
              refresh()
              if (open) detailOf(open.row).then(d => setOpen(o => o && { ...o, detail: d })).catch(() => {})
            } catch (e) { fail(e) }
          }}
          onClose={() => setPicker(null)}
        />
      )}

      {help && <ShortcutHelp onClose={() => setHelp(false)} />}

      {compose && (
        <ComposeDialog
          key={compose.seq} account={account} data={compose}
          onClose={closeCompose}
          onSent={refused => {
            closeCompose()
            notify({ text: refused.length
              ? `Sent, but the server refused ${refused.join(', ')}`
              : 'Message sent' })
            refresh()
          }}
        />
      )}
    </div>
  )
}

function ToolButton({ icon, title, onClick }: {
  icon: string; title: string; onClick: (e: React.MouseEvent) => void
}) {
  return (
    <button className="btn-icon" title={title} aria-label={title} onClick={onClick}>
      <span aria-hidden="true" className="material-icons-outlined">{icon}</span>
    </button>
  )
}

function EmptyState({ query, syncing }: { query: string; syncing: boolean }) {
  const inbox = query === DEFAULT_QUERY
  return (
    <div className="empty-state">
      <span aria-hidden="true" className="material-icons-outlined icon">{syncing ? 'cloud_sync' : inbox ? 'inbox' : 'search_off'}</span>
      <div>{syncing ? 'Your mail is on its way. Messages appear here as they arrive.'
                    : inbox ? 'Inbox zero. Nicely done.' : 'Nothing matches.'}</div>
    </div>
  )
}

function LabelMenu({ account, menu, onClose, onChanged, onError }: {
  account: string; menu: { label: SidebarLabel; x: number; y: number }
  onClose: () => void; onChanged: () => void; onError: (e: unknown) => void
}) {
  const { label } = menu
  const set = (key: string, value: string) =>
    api.setLabelSetting(account, label.name, key, value).then(onChanged).catch(onError)
  const top = Math.min(menu.y, window.innerHeight - 330)
  const left = Math.min(menu.x, window.innerWidth - 230)
  return (
    <>
      <div className="label-context-backdrop" onClick={onClose} />
      <div className="label-context-menu" style={{ top, left }} role="menu">
        <div className="label-context-title">{label.name}</div>
        <div className="label-context-section">In label list</div>
        {(['show', 'unread', 'hide'] as const).map(v => (
          <button key={v} className={`label-context-item ${label.visibility === v ? 'active' : ''}`}
                  onClick={() => set('list_visibility', v)}>
            {v === 'show' ? 'Show' : v === 'unread' ? 'Show if unread' : 'Hide'}
          </button>
        ))}
        <div className="label-context-divider" />
        <div className="label-context-section">In message list</div>
        {(['show', 'hide'] as const).map(v => (
          <button key={v} className={`label-context-item ${label.message_visibility === v ? 'active' : ''}`}
                  onClick={() => set('message_visibility', v)}>
            {v === 'show' ? 'Show' : 'Hide'}
          </button>
        ))}
        <div className="label-context-divider" />
        <button className="label-context-item" onClick={() => {
          const name = prompt('Rename label', label.name)?.trim()
          if (name && name !== label.name) api.renameLabel(account, label.name, name).then(onChanged).catch(onError)
        }}>Rename…</button>
        <button className="label-context-item danger" onClick={() => {
          if (confirm(`Remove the label "${label.name}" from every message? Messages stay where they are.`)) {
            api.deleteLabel(account, label.name).then(onChanged).catch(onError)
          }
        }}>Remove label</button>
      </div>
    </>
  )
}

const SHORTCUTS: [string, string][] = [
  ['j / k', 'Next / previous conversation'], ['o or Enter', 'Open'], ['u or Esc', 'Back to list'],
  ['x', 'Select conversation'], ['e', 'Archive'], ['#', 'Delete'], ['!', 'Report spam'],
  ['s', 'Star'], ['Shift+I / Shift+U', 'Mark read / unread'], ['l', 'Labels'],
  ['c', 'Compose'], ['r / a / f', 'Reply / reply all / forward'], ['/', 'Search'], ['?', 'This help'],
]

function ShortcutHelp({ onClose }: { onClose: () => void }) {
  return (
    <div className="settings-overlay" onClick={onClose}>
      <div className="shortcut-help" role="dialog" aria-label="Keyboard shortcuts" onClick={e => e.stopPropagation()}>
        <div className="settings-header">
          <h2>Keyboard shortcuts</h2>
          <button className="btn-icon" onClick={onClose} aria-label="Close">
            <span aria-hidden="true" className="material-icons-outlined">close</span>
          </button>
        </div>
        <table>
          <tbody>
            {SHORTCUTS.map(([k, d]) => <tr key={k}><td><kbd>{k}</kbd></td><td>{d}</td></tr>)}
          </tbody>
        </table>
      </div>
    </div>
  )
}
