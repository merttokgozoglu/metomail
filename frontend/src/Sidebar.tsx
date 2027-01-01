import { useState } from 'react'
import type { Account, Sidebar as SidebarData, SidebarLabel, SyncStatus } from './api'
import { notSyncing } from './SyncProgress'
import { avatarColor } from './util'

const MAX_LABELS = 12

interface Props {
  accounts: Account[]
  current: Account
  statuses: Record<string, SyncStatus>
  data: SidebarData | null
  activeQuery: string
  canCompose: boolean
  onCompose: () => void
  /** Without SMTP: where to set it up. */
  onSetUpSending?: () => void
  onSwitchAccount: (id: string) => void
  onAddAccount: () => void
  onOpen: (key: string, query: string) => void
  onLabelMenu: (label: SidebarLabel, x: number, y: number) => void
}

export function Sidebar({ accounts, current, statuses, data, activeQuery, canCompose, onCompose, onSetUpSending,
                          onSwitchAccount, onAddAccount, onOpen, onLabelMenu }: Props) {
  const [moreViews, setMoreViews] = useState(false)
  const [moreLabels, setMoreLabels] = useState(false)
  const [switcher, setSwitcher] = useState(false)

  const views = data?.views ?? []
  const main = views.filter(v => !v.more)
  const extra = views.filter(v => v.more)
  const labels = [...(data?.labels ?? [])].sort((a, b) =>
    (b.unread > 0 ? 1 : 0) - (a.unread > 0 ? 1 : 0) || a.name.localeCompare(b.name))
  const visible = labels.filter(l => l.visibility === 'show' || (l.visibility === 'unread' && l.unread > 0))
  const hidden = labels.filter(l => !visible.includes(l))
  const shownLabels = moreLabels ? [...visible, ...hidden] : visible.slice(0, MAX_LABELS)
  const hasMoreLabels = visible.length > MAX_LABELS || hidden.length > 0

  return (
    <nav className="sidebar" aria-label="Mailboxes">
      <div className="account-switcher">
        <button className="account-current" onClick={() => setSwitcher(s => !s)}
                aria-expanded={switcher} aria-haspopup="menu">
          <span className="account-avatar" style={{ background: avatarColor(current.email) }}>
            {(current.name || current.email).charAt(0).toUpperCase()}
          </span>
          <span className="account-label">
            <span className="account-name">{current.name || current.email.split('@')[0]}</span>
            <span className="account-email">{current.email}</span>
          </span>
          <StatusDot status={statuses[current.id]} />
          <span aria-hidden="true" className="material-icons-outlined">{switcher ? 'expand_less' : 'expand_more'}</span>
        </button>
        {switcher && (
          <div className="account-menu" role="menu">
            {accounts.map(a => (
              <button key={a.id} role="menuitem"
                      className={`account-menu-item ${a.id === current.id ? 'active' : ''}`}
                      onClick={() => { setSwitcher(false); onSwitchAccount(a.id) }}>
                <span className="account-avatar small" style={{ background: avatarColor(a.email) }}>
                  {(a.name || a.email).charAt(0).toUpperCase()}
                </span>
                <span className="account-email">{a.email}</span>
                <StatusDot status={statuses[a.id]} />
              </button>
            ))}
            <button className="account-menu-item add" role="menuitem"
                    onClick={() => { setSwitcher(false); onAddAccount() }}>
              <span aria-hidden="true" className="material-icons-outlined">add</span>
              Add account
            </button>
          </div>
        )}
      </div>

      {canCompose ? (
        <button className="compose-btn" onClick={onCompose} title="Compose (c)">
          <span aria-hidden="true" className="material-icons-outlined">edit</span>
          Compose
        </button>
      ) : current.kind === 'local' ? (
        // A local archive cannot send; what it needs is mail to import.
        <button className="compose-btn compose-off" onClick={onSetUpSending}
                title="A local archive cannot send. Import Tuta exports or Maildir backups in Settings → Accounts.">
          <span aria-hidden="true" className="material-icons-outlined">move_to_inbox</span>
          Import mail
        </button>
      ) : (
        // It used to vanish without a word when the account had no SMTP server.
        <button className="compose-btn compose-off" onClick={onSetUpSending}
                title="This account has no outgoing (SMTP) server. Set one up in Settings → Accounts.">
          <span aria-hidden="true" className="material-icons-outlined">edit_off</span>
          Set up sending
        </button>
      )}

      {main.map(v => (
        <Item key={v.key} icon={v.icon} label={v.label} count={v.count}
              active={activeQuery === v.query} onClick={() => onOpen(v.key, v.query)} />
      ))}
      {extra.length > 0 && (
        <Item icon={moreViews ? 'expand_less' : 'expand_more'} label={moreViews ? 'Less' : 'More'}
              muted onClick={() => setMoreViews(m => !m)} />
      )}
      {moreViews && extra.map(v => (
        <Item key={v.key} icon={v.icon} label={v.label} count={v.count}
              active={activeQuery === v.query} onClick={() => onOpen(v.key, v.query)} />
      ))}

      {(data?.folders.length ?? 0) > 0 && <div className="sidebar-section">Folders</div>}
      {data?.folders.map(f => (
        <Item key={f.name} icon="folder" label={f.display} count={f.unread}
              active={activeQuery === f.query} onClick={() => onOpen(`folder:${f.name}`, f.query)} />
      ))}

      {labels.length > 0 && <div className="sidebar-section">Labels</div>}
      {shownLabels.map(l => (
        <Item key={l.name} icon="label" label={l.name} count={l.unread}
              active={activeQuery === l.query} dimmed={!visible.includes(l)}
              onClick={() => onOpen(`label:${l.name}`, l.query)}
              onContextMenu={(x, y) => onLabelMenu(l, x, y)} />
      ))}
      {hasMoreLabels && (
        <Item icon={moreLabels ? 'expand_less' : 'expand_more'} muted
              label={moreLabels ? 'Less' : `More${hidden.length ? ` (${hidden.length} hidden)` : ''}`}
              onClick={() => setMoreLabels(m => !m)} />
      )}
    </nav>
  )
}

function Item({ icon, label, count, active, dimmed, muted, onClick, onContextMenu }: {
  icon: string; label: string; count?: number; active?: boolean; dimmed?: boolean; muted?: boolean
  onClick: () => void; onContextMenu?: (x: number, y: number) => void
}) {
  return (
    <button
      className={`sidebar-item ${active ? 'active' : ''} ${count ? 'has-unread' : ''} ${dimmed ? 'dimmed' : ''} ${muted ? 'sidebar-more' : ''}`}
      onClick={onClick}
      onContextMenu={onContextMenu ? e => { e.preventDefault(); onContextMenu(e.clientX, e.clientY) } : undefined}
      // The ⋮ menu is a mouse target inside the button; from the keyboard it
      // opens with the context-menu key or Shift+F10, as elsewhere.
      onKeyDown={onContextMenu ? e => {
        if (e.key === 'ContextMenu' || (e.key === 'F10' && e.shiftKey)) {
          e.preventDefault()
          const r = e.currentTarget.getBoundingClientRect()
          onContextMenu(r.right - 24, r.bottom)
        }
      } : undefined}
      aria-haspopup={onContextMenu ? 'menu' : undefined}
      aria-current={active ? 'page' : undefined}
    >
      <span aria-hidden="true" className="sidebar-icon material-icons-outlined">{icon}</span>
      <span className="sidebar-label">{label}</span>
      {!!count && <span className="count">{count.toLocaleString()}</span>}
      {onContextMenu && (
        <span aria-hidden="true" className="sidebar-item-menu material-icons-outlined"
              onClick={e => { e.stopPropagation(); const r = (e.target as HTMLElement).getBoundingClientRect(); onContextMenu(r.left, r.bottom) }}>
          more_vert
        </span>
      )}
    </button>
  )
}

/** Sync state next to the account. A partial sync (some folder or message
 *  failed, the rest arrived) used to show nothing at all; it gets a warning. */
export function StatusDot({ status }: { status?: SyncStatus }) {
  if (!status) return null
  if (status.state === 'error') {
    return <span className="status-dot error" role="img" aria-label={`Sync failed: ${status.error}`}
                 title={status.error}>!</span>
  }
  if (status.state === 'syncing') return <span className="status-dot syncing" title="Syncing" />
  if (status.error_kind === 'partial' && status.error) {
    const behind = notSyncing(status)
    return <span className="status-dot warning" role="img" aria-label={behind || status.error}
                 title={behind ? `${behind}\n${status.error}` : status.error}>!</span>
  }
  return null
}
