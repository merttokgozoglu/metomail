import type { FormEvent, RefObject } from 'react'

interface Props {
  drawer: boolean
  onMenu: () => void
  search: string
  onSearchChange: (search: string) => void
  onSearch: (e: FormEvent) => void
  searchRef: RefObject<HTMLInputElement | null>
  theme: string
  onCycleTheme: () => void
  onHelp: () => void
  onSettings: () => void
  syncing: boolean
  onSync: () => void
}

/** The bar across the top: the phone's menu button, search, and the shortcut
 *  list, theme, Settings and Sync buttons. */
export function MailboxHeader({ drawer, onMenu, search, onSearchChange, onSearch, searchRef, theme, onCycleTheme,
                                onHelp, onSettings, syncing, onSync }: Props) {
  return (
    <header className="header">
      <button className="btn-icon menu-btn" onClick={onMenu}
              aria-label="Mailboxes" aria-expanded={drawer}>
        <span aria-hidden="true" className="material-icons-outlined">menu</span>
      </button>
      <div className="logo">
        <span aria-hidden="true" className="logo-icon material-icons-outlined">mail</span>
        metomail
      </div>
      <form className="search-box" onSubmit={onSearch} role="search">
        <span aria-hidden="true" className="search-icon material-icons-outlined">search</span>
        <input ref={searchRef} type="search" value={search} onChange={e => onSearchChange(e.target.value)}
               placeholder="Search mail — from: to: subject: is:unread has:attachment larger:5M newer_than:7d"
               aria-label="Search mail" />
        <span className="search-shortcut">/</span>
      </form>
      <div className="header-actions">
        <button className="btn-icon" onClick={onHelp} title="Keyboard shortcuts (?)">
          <span aria-hidden="true" className="material-icons-outlined">keyboard</span>
        </button>
        <button className="btn-icon" onClick={onCycleTheme} title={`Theme: ${theme}`}>
          <span aria-hidden="true" className="material-icons-outlined">
            {theme === 'dark' ? 'dark_mode' : theme === 'light' ? 'light_mode' : 'brightness_auto'}
          </span>
        </button>
        <button className="btn-icon" onClick={onSettings} title="Settings">
          <span aria-hidden="true" className="material-icons-outlined">settings</span>
        </button>
        <button className={`btn ${syncing ? 'syncing' : ''}`}
                onClick={onSync} title="Sync now">
          <span aria-hidden="true" className={`material-icons-outlined ${syncing ? 'spin' : ''}`}
                style={{ fontSize: 18 }}>sync</span>
          {syncing ? 'Syncing…' : 'Sync'}
        </button>
      </div>
    </header>
  )
}
