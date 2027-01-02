import { useCallback, useEffect, useRef, useState } from 'react'
import * as api from '../api'
import type { Account, AllowedImages, Preferences, ServerConfig, Sidebar as SidebarData, SidebarLabel,
              SyncStatus, Thread } from '../api'
import { ComposeDialog } from '../ComposeDialog'
import { LabelPicker } from '../LabelPicker'
import type { SettingsTab } from '../Settings'
import { Sidebar } from '../Sidebar'
import { Unsearched } from '../Unsearched'
import { SyncBanner } from '../SyncProgress'
import { ThreadList } from '../ThreadList'
import { ThreadView } from '../ThreadView'
import { EmptyState } from './EmptyState'
import { LabelMenu } from './LabelMenu'
import { ListToolbar } from './ListToolbar'
import { MailboxHeader } from './MailboxHeader'
import { ShortcutHelp } from './ShortcutHelp'
import { UndoToast, useToast } from './Toast'
import { useCompose } from './useCompose'
import { useListActions } from './useListActions'
import { useOpenThread } from './useOpenThread'
import { useShortcuts } from './useShortcuts'
import { useSyncRefresh } from './useSyncRefresh'
import { useThreadList } from './useThreadList'
import { DEFAULT_QUERY, placeOf, useViewHistory } from './useViewHistory'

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

/** One account's mailbox: the header, the sidebar, and the list or the open
 *  conversation, with what opens over them. The state and what changes it
 *  are in the hooks next to this file. */
export function Mailbox({ account, accounts, statuses, config, prefs, allowed, theme, onCycleTheme,
                          onSwitchAccount, onAddAccount, onOpenSettings, onAllowedChanged }: MailboxProps) {
  const aid = account.id
  const conversation = prefs?.conversation_view ?? true
  const pageSize = prefs?.page_size ?? 50

  // The view in the current history entry: a reload stays in it.
  const [start] = useState(() => placeOf(history.state, aid))
  const [query, setQuery] = useState(start.q)
  // The sidebar entry being viewed; tells the server which copies an action moves.
  const [view, setView] = useState<string | null>(start.key)
  const [sidebar, setSidebar] = useState<SidebarData | null>(null)
  const [labelMenu, setLabelMenu] = useState<{ label: SidebarLabel; x: number; y: number } | null>(null)
  // The rows labels go to. Thread ids alone failed in the message view, where
  // a row is one message ("Invalid thread id").
  const [picker, setPicker] = useState<{ x: number; y: number; items: Thread[] } | null>(null)
  const [help, setHelp] = useState(false)
  const searchRef = useRef<HTMLInputElement>(null)
  const status = statuses[aid]
  const canSend = !!account.smtp

  const { toast, setToast, notify, fail } = useToast()

  const refreshSidebar = useCallback(() => {
    api.sidebar(aid).then(setSidebar).catch(() => {})
  }, [aid])

  const rows = useThreadList(aid, query, pageSize, conversation, fail)
  const { page, list, loading, snippets, cursor, setCursor, checked, setChecked, threads, load, reload } = rows
  const thread = useOpenThread({ aid, view, query, rows, pageSize, conversation, fail, refreshSidebar })
  const { open, openAt, pane, openThread, closeThread, clearOpen, navigate } = thread

  const refresh = useCallback(() => {
    reload()
    refreshSidebar()
  }, [reload, refreshSidebar])

  useEffect(() => { refreshSidebar() }, [refreshSidebar])
  useSyncRefresh(status, open, rows, pageSize, refresh)

  const { search, setSearch, drawer, openDrawer, closeDrawer, goTo, submitSearch } = useViewHistory({
    aid, query, setQuery, view, setView, load, reload, clearOpen, refreshSidebar })
  const { compose, openCompose, closeCompose, reply, forward, editDraft, draftBusy, sent } =
    useCompose(aid, account.email, notify)
  // The conversation on screen when a send finishes, which may not be the one it began in.
  const openNow = useRef(open)
  useEffect(() => { openNow.current = open }, [open])
  const actions = useListActions({ account, view, rows, thread, refresh, refreshSidebar, notify, fail })
  const { targets, perform, toggleStar, applyLabels } = actions
  useShortcuts({ paused: compose !== null || picker !== null || labelMenu !== null, help, setHelp, searchRef,
                 canSend, rows, thread, actions, composer: { openCompose, reply, forward }, setPicker })

  const total = list?.total ?? 0
  const hiddenLabels = new Set((sidebar?.labels ?? []).filter(l => l.message_visibility === 'hide')
                                                       .map(l => l.name))
  const labelNames = (sidebar?.labels ?? []).map(l => l.name)
  const folderNames = account.topology === 'folders'
    ? [...Object.values(account.role_folders ?? account.roles), ...(sidebar?.folders ?? []).map(f => f.name)]
    : []

  return (
    <div className="app">
      <MailboxHeader
        drawer={drawer} onMenu={drawer ? closeDrawer : openDrawer}
        search={search} onSearchChange={setSearch} onSearch={submitSearch} searchRef={searchRef}
        theme={theme} onCycleTheme={onCycleTheme}
        onHelp={() => setHelp(true)}
        onSettings={() => onOpenSettings()}
        syncing={status?.state === 'syncing'} percent={status?.percent_of === 'sync' ? status.percent : null}
        onSync={() => api.syncAccount(aid).catch(fail)}
      />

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
              foundIn={open.row.found_in?.messages}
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
              onEditDraft={canSend ? editDraft : undefined}
              draftBusy={draftBusy}
              onAllowedChanged={onAllowedChanged}
              hiddenLabels={hiddenLabels}
            />
          ) : (
            <>
              <ListToolbar
                threads={threads} checked={checked} onChecked={setChecked}
                list={list} page={page} pageSize={pageSize} query={query} view={view}
                onAction={a => perform(a)}
                onLabels={e => setPicker({ x: e.clientX, y: e.clientY + 12, items: targets() })}
                onRefresh={refresh}
                onPage={p => load(query, p)}
              />
              {list?.ignored.length ? (
                <div className="search-note">
                  Ignored operators metomail cannot search locally: {list.ignored.join(', ')}
                </div>
              ) : null}
              {list?.unsearched && (
                <div className="search-note" role="status">
                  This search can miss what is only in an attached document: <Unsearched {...list.unsearched} />
                </div>
              )}
              {list?.too_common && (
                <div className="search-note" role="status">
                  Attached documents were not searched: these words are in too many of them. In quotes
                  they are looked for as they stand.
                </div>
              )}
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

      {toast && <UndoToast toast={toast} onClose={() => setToast(null)} onError={fail} />}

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
            await applyLabels(picker.items, add, remove)
          }}
          onClose={() => setPicker(null)}
        />
      )}

      {help && <ShortcutHelp onClose={() => setHelp(false)} />}

      {compose && (
        <ComposeDialog
          key={compose.seq} account={account} data={compose}
          onClose={closeCompose}
          onSent={async refused => {
            const draftId = compose.draftId
            // A sent draft moved to Trash: its conversation on screen would still
            // offer Edit draft, and sending it again would send it twice.
            if (await sent(compose, refused) &&
                openNow.current?.detail.messages.some(msg => msg.id === draftId)) closeThread()
            refresh()
          }}
        />
      )}
    </div>
  )
}
