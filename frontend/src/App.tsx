import { useCallback, useEffect, useMemo, useState } from 'react'
import * as api from './api'
import type { Account, AllowedImages, Preferences, ServerConfig, SyncStatus } from './api'
import { AccountForm } from './AccountForm'
import { Mailbox } from './mailbox/Mailbox'
import { Settings, type SettingsTab } from './Settings'
import { useTheme } from './useTheme'

// These lived here before the mailbox had its own modules; the tests still import them from here.
export { FILL_EVERY_MS } from './mailbox/useSyncRefresh'
export { undoFor, undoFromOrigins } from './mailbox/useListActions'
export { placeOf, type Place } from './mailbox/useViewHistory'

const ACCOUNT_KEY = 'metomail-account'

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
