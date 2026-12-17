import { useEffect, useState, type FormEvent } from 'react'
import * as api from './api'
import type { Account, ImagePolicy, OAuthClientConfig, Preferences, ServerConfig } from './api'
import { ServerFields, useRevealed } from './AccountForm'
import { GoogleClientSetup, GoogleSignInButton } from './GoogleSignIn'
import { LANGUAGE_CODES, languageName } from './util'

export type SettingsTab = 'general' | 'accounts' | 'images' | 'security'
type Tab = SettingsTab

interface Props {
  accounts: Account[]
  config: ServerConfig | null
  prefs: Preferences | null
  onPrefs: (p: Preferences) => void
  onAccountsChanged: () => Promise<unknown>
  onAllowedChanged: () => void
  onAddAccount: () => void
  onSignOut: () => void
  onClose: () => void
  initialTab?: SettingsTab
}

export function Settings(props: Props) {
  const [tab, setTab] = useState<Tab>(props.initialTab ?? 'general')
  useEffect(() => {
    const h = (e: KeyboardEvent) => { if (e.key === 'Escape') props.onClose() }
    window.addEventListener('keydown', h)
    return () => window.removeEventListener('keydown', h)
  }, [props])

  const tabs: [Tab, string, string][] = [
    ['general', 'tune', 'General'], ['accounts', 'manage_accounts', 'Accounts'],
    ['images', 'image', 'Images'], ['security', 'lock', 'Security'],
  ]
  return (
    <div className="settings-overlay" onClick={e => { if (e.target === e.currentTarget) props.onClose() }}>
      <div className="settings-dialog" role="dialog" aria-label="Settings">
        <div className="settings-header">
          <h2>Settings</h2>
          <button className="btn-icon" onClick={props.onClose} aria-label="Close">
            <span aria-hidden="true" className="material-icons-outlined">close</span>
          </button>
        </div>
        <div className="settings-tabs" role="tablist">
          {tabs.map(([key, icon, label]) => (
            <button key={key} role="tab" aria-selected={tab === key}
                    className={`settings-tab ${tab === key ? 'active' : ''}`} onClick={() => setTab(key)}>
              <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 18 }}>{icon}</span>{label}
            </button>
          ))}
        </div>
        <div className="settings-body">
          {tab === 'general' && <General {...props} />}
          {tab === 'accounts' && <Accounts {...props} />}
          {tab === 'images' && <Images onChanged={props.onAllowedChanged} />}
          {tab === 'security' && <Security {...props} />}
        </div>
      </div>
    </div>
  )
}

function Toggle({ on, onChange, label }: { on: boolean; onChange: (v: boolean) => void; label: string }) {
  return (
    <button type="button" className={`settings-toggle ${on ? 'on' : ''}`} role="switch" aria-checked={on}
            aria-label={label} onClick={() => onChange(!on)}>
      <div className="settings-toggle-thumb" />
    </button>
  )
}

function Row({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <div className="settings-pref-row">
      <div className="settings-pref-info">
        <div className="settings-pref-label">{label}</div>
        {hint && <div className="settings-pref-hint">{hint}</div>}
      </div>
      {children}
    </div>
  )
}

function General({ prefs, onPrefs, config }: Props) {
  const [error, setError] = useState('')
  if (!prefs) return <div className="settings-loading">Loading…</div>
  const save = async (patch: Partial<Preferences>) => {
    try { onPrefs(await api.setPreferences(patch)); setError('') }
    catch (e) { setError(e instanceof Error ? e.message : 'Could not save') }
  }
  const translationOn = !!config?.translation.enabled
  return (
    <div className="settings-section">
      {error && <div className="form-error">{error}</div>}
      <Row label="Conversation view" hint="Group replies into conversations, like Gmail.">
        <Toggle on={prefs.conversation_view} label="Conversation view"
                onChange={v => save({ conversation_view: v })} />
      </Row>
      <Row label="Conversations per page">
        <select value={prefs.page_size} onChange={e => save({ page_size: Number(e.target.value) })}>
          {[25, 50, 100].map(n => <option key={n} value={n}>{n}</option>)}
        </select>
      </Row>
      <Row label="Translation"
           hint={translationOn ? `Messages you translate are sent to ${config?.translation.host}.`
                               : 'Set METOMAIL_TRANSLATE_URL to a LibreTranslate server to enable it.'}>
        {translationOn ? (
          <select value={prefs.translation_target}
                  onChange={e => save({ translation_target: e.target.value })}>
            {LANGUAGE_CODES.map(c => <option key={c} value={c}>{languageName(c)}</option>)}
          </select>
        ) : <span className="muted small">Off</span>}
      </Row>
      {translationOn && (
        <Row label="Translate automatically"
             hint="Messages detected in these languages are translated when opened.">
          <div className="chip-list">
            {prefs.auto_translate.map((r, i) => (
              <span key={i} className="settings-domain-tag">
                {languageName(r.from)} → {languageName(r.to)}
                <button className="settings-remove-btn" aria-label="Remove"
                        onClick={() => save({ auto_translate: prefs.auto_translate.filter((_, j) => j !== i) })}>
                  <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 14 }}>close</span>
                </button>
              </span>
            ))}
            <select value="" aria-label="Add language"
                    onChange={e => e.target.value && save({ auto_translate: [...prefs.auto_translate,
                      { from: e.target.value, to: prefs.translation_target }] })}>
              <option value="">Add language…</option>
              {LANGUAGE_CODES.filter(c => c !== prefs.translation_target)
                .map(c => <option key={c} value={c}>{languageName(c)}</option>)}
            </select>
          </div>
        </Row>
      )}
    </div>
  )
}

function Accounts({ accounts, onAccountsChanged, onAddAccount }: Props) {
  const [editing, setEditing] = useState<string | null>(accounts.length === 1 ? accounts[0].id : null)
  const [google, setGoogle] = useState<OAuthClientConfig | null>(null)
  useEffect(() => { api.googleConfig().then(setGoogle).catch(() => {}) }, [])
  return (
    <div className="settings-section">
      {accounts.map(a => (
        <div key={a.id} className="account-card">
          <button className="account-card-head" onClick={() => setEditing(e => e === a.id ? null : a.id)}>
            <span aria-hidden="true" className="material-icons-outlined">{a.topology === 'allmail' ? 'mark_email_read' : 'mail'}</span>
            <span className="grow">
              <strong>{a.email}</strong>
              <span className="muted small"> · {a.imap.host}{a.status?.state === 'error' ? ' · sync failing'
                : a.status?.error_kind === 'partial' ? ' · some messages not syncing' : ''}</span>
            </span>
            <span aria-hidden="true" className="material-icons-outlined">{editing === a.id ? 'expand_less' : 'expand_more'}</span>
          </button>
          {editing === a.id && <AccountEditor account={a} google={google} onChanged={onAccountsChanged} />}
        </div>
      ))}
      <button className="settings-add-btn" onClick={onAddAccount}>
        <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 18 }}>add</span> Add account
      </button>
      <details className="settings-subsection" open={!!google?.configured}>
        <summary className="settings-subtitle">
          Google sign-in <span className="muted small">(experimental, instead of app passwords)</span>
        </summary>
        <GoogleClientSetup config={google} onSaved={setGoogle} />
      </details>
    </div>
  )
}

function AccountEditor({ account, google, onChanged }: {
  account: Account; google: OAuthClientConfig | null; onChanged: () => Promise<unknown>
}) {
  const [name, setName] = useState(account.name)
  const [signature, setSignature] = useState(account.signature)
  const [password, setPassword] = useState('')
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null)
  const messageRef = useRevealed<HTMLDivElement>(message)
  const [busy, setBusy] = useState(false)

  const save = async (update: api.AccountUpdate, done = 'Saved') => {
    setBusy(true)
    try {
      await api.updateAccount(account.id, update)
      await onChanged()
      setMessage({ ok: true, text: done })
    } catch (e) {
      setMessage({ ok: false, text: e instanceof Error ? e.message : 'Could not save' })
    } finally { setBusy(false) }
  }

  const submit = (e: FormEvent) => {
    e.preventDefault()
    save({ name, signature })
  }

  return (
    <form className="account-editor" onSubmit={submit}>
      {message && <div className={message.ok ? 'form-ok' : 'form-error'} ref={messageRef}
                       role={message.ok ? 'status' : 'alert'}>{message.text}</div>}
      <label className="field"><span>Name shown to recipients</span>
        <input value={name} onChange={e => setName(e.target.value)} /></label>
      <label className="field"><span>Signature</span>
        <textarea rows={3} value={signature} onChange={e => setSignature(e.target.value)} /></label>
      <Row label="Save sent mail to Sent"
           hint="Turn off if your provider files sent mail itself (Gmail does).">
        <Toggle on={account.save_sent} label="Save sent mail"
                onChange={v => save({ save_sent: v })} />
      </Row>
      <Row label="Sync this account">
        <Toggle on={account.sync_enabled} label="Sync" onChange={v => save({ sync_enabled: v })} />
      </Row>
      <div className="form-actions">
        <button className="btn-primary" type="submit" disabled={busy}>Save</button>
      </div>

      <div className="settings-subsection">
        {account.auth === 'oauth' ? (
          <>
            <p className="small">
              <span aria-hidden="true" className="material-icons-outlined inline-icon">verified_user</span>
              Signs in with Google as <strong>{account.imap.username}</strong>. If access was revoked or
              has expired, sign in again; mail and folders stay as they are.
            </p>
            <div className="form-actions">
              <GoogleSignInButton accountId={account.id} label="Sign in with Google again" primary={false}
                                  onDone={async () => { await onChanged(); setMessage({ ok: true, text: 'Signed in with Google' }) }}
                                  onError={text => setMessage({ ok: false, text })} />
            </div>
          </>
        ) : account.provider === 'gmail' && (
          <>
            <p className="muted small">
              Instead of an app password, this account can sign in with Google.
              {!google?.configured && ' Set up Google sign-in below first.'}
            </p>
            {google?.configured && (
              <div className="form-actions">
                <GoogleSignInButton accountId={account.id} label="Switch to Google sign-in" primary={false}
                                    onDone={async () => { await onChanged(); setMessage({ ok: true, text: 'Now signs in with Google' }) }}
                                    onError={text => setMessage({ ok: false, text })} />
              </div>
            )}
          </>
        )}
        <label className="field">
          <span>{account.auth === 'oauth' ? 'Use an app password instead' : 'New password'}</span>
          <input type="password" value={password} autoComplete="new-password"
                 onChange={e => setPassword(e.target.value)} /></label>
        <div className="form-actions">
          <button className="btn-secondary" type="button" disabled={busy || !password}
                  onClick={() => save({ password }, account.auth === 'oauth'
                    ? 'Now signs in with the app password' : 'Password updated and verified')
                    .then(() => setPassword(''))}>
            {account.auth === 'oauth' ? 'Switch to app password' : 'Update password'}
          </button>
        </div>
      </div>

      {account.auth === 'password' && (
        <ServerEditor account={account} busy={busy}
                      onSave={update => save(update, 'Server settings checked and saved')} />
      )}

      <div className="settings-subsection">
        <div className="muted small">
          IMAP {account.imap.host}:{account.imap.port} ({account.imap.security}) ·
          SMTP {account.smtp ? `${account.smtp.host}:${account.smtp.port}` : 'not configured'} ·
          {account.topology === 'allmail' ? ' Gmail labels' : ' folders'}
        </div>
        <div className="form-actions">
          <button className="btn-danger" type="button" onClick={async () => {
            if (!confirm(`Remove ${account.email} from metomail? Nothing on the mail server is deleted.`)) return
            const wipe = confirm('Also delete the local copy of this mailbox? Choose Cancel to keep it on disk.')
            await api.deleteAccount(account.id, wipe)
            await onChanged()
          }}>Remove account</button>
        </div>
      </div>
    </form>
  )
}

/** The account's servers, editable after it was added (the product audit
 *  found no way to fix a port or add sending later). The server checks the
 *  IMAP and SMTP logins before saving. */
function ServerEditor({ account, busy, onSave }: {
  account: Account; busy: boolean; onSave: (update: api.AccountUpdate) => Promise<unknown>
}) {
  const [imap, setImap] = useState<api.Server>(account.imap)
  const [sending, setSending] = useState(!!account.smtp)
  const [smtp, setSmtp] = useState<api.Server>(account.smtp ?? {
    host: `smtp.${account.email.split('@')[1] ?? ''}`, port: 465, security: 'ssl', username: account.imap.username,
  })
  const [smtpPassword, setSmtpPassword] = useState('')
  const same = (a: api.Server, b: api.Server | null) =>
    !!b && a.host === b.host && a.port === b.port && a.security === b.security && a.username === b.username

  const submit = () => {
    const update: api.AccountUpdate = {}
    if (!same(imap, account.imap)) update.imap = imap
    if (!sending && account.smtp) update.smtp_off = true
    if (sending && (!same(smtp, account.smtp) || smtpPassword)) {
      update.smtp = smtp
      if (smtpPassword) update.smtp_password = smtpPassword
    }
    if (Object.keys(update).length) onSave(update).then(() => setSmtpPassword(''))
  }

  return (
    <details className="settings-subsection server-editor">
      <summary className="settings-subtitle">Server settings</summary>
      <p className="muted small">
        Changing the server keeps this account's mail. To read another mailbox, add it as a new account.
      </p>
      <ServerFields title="Incoming (IMAP)" value={imap} onChange={setImap}
                    defaults={{ ssl: 993, starttls: 143, none: 143 }} />
      <label className="check">
        <input type="checkbox" checked={sending} onChange={e => setSending(e.target.checked)} />
        Send mail from this account (SMTP)
      </label>
      {sending && (
        <>
          <ServerFields title="Outgoing (SMTP)" value={smtp} onChange={setSmtp}
                        defaults={{ ssl: 465, starttls: 587, none: 25 }} />
          <label className="field">
            <span>SMTP password <em>(only if different from the account's)</em></span>
            <input type="password" value={smtpPassword} autoComplete="off"
                   onChange={e => setSmtpPassword(e.target.value)} />
          </label>
        </>
      )}
      <div className="form-actions">
        <button className="btn-secondary" type="button" disabled={busy} onClick={submit}>
          {busy ? 'Checking…' : 'Check and save'}
        </button>
      </div>
    </details>
  )
}

function Images({ onChanged }: { onChanged: () => void }) {
  const [policy, setPolicy] = useState<ImagePolicy | null>(null)
  const [entry, setEntry] = useState('')
  const [error, setError] = useState('')
  useEffect(() => { api.getImagePolicy().then(setPolicy).catch(() => {}) }, [])
  const change = async (c: api.ImagePolicyChange) => {
    try { setPolicy(await api.updateImagePolicy(c)); onChanged(); setError(''); return true }
    catch (e) { setError(e instanceof Error ? e.message : 'Could not save'); return false }
  }
  if (!policy) return <div className="settings-loading">Loading…</div>
  const add = (e: FormEvent) => {
    e.preventDefault()
    const items = entry.split(/[\s,]+/).map(s => s.trim().toLowerCase()).filter(Boolean)
    // Keep what was typed when it is refused, so it can be corrected.
    change({ add_senders: items.filter(i => i.includes('@')), add_domains: items.filter(i => !i.includes('@')) })
      .then(ok => { if (ok) setEntry('') })
  }
  return (
    <div className="settings-section">
      <p className="settings-desc">
        Remote images are blocked by default: loading one tells the sender when and where you read
        their mail. Allow them for senders and domains you trust.
      </p>
      {error && <div className="form-error">{error}</div>}
      {Object.entries(policy.group_info).map(([id, g]) => (
        <Row key={id} label={g.label} hint={g.domains.join(', ')}>
          <Toggle on={!!policy.groups[id]} label={g.label}
                  onChange={v => change({ groups: { [id]: v } })} />
        </Row>
      ))}
      <form className="settings-add-form" onSubmit={add}>
        <input value={entry} onChange={e => setEntry(e.target.value)}
               placeholder="example.com or person@example.com (several at once are fine)" />
        <button className="settings-add-btn" type="submit">Allow</button>
      </form>
      <div className="chip-list">
        {policy.domains.map(d => (
          <span key={d} className="settings-domain-tag">{d}
            <button className="settings-remove-btn" aria-label={`Remove ${d}`}
                    onClick={() => change({ remove_domains: [d] })}>
              <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 14 }}>close</span></button>
          </span>
        ))}
        {policy.senders.map(s => (
          <span key={s} className="settings-domain-tag">{s}
            <button className="settings-remove-btn" aria-label={`Remove ${s}`}
                    onClick={() => change({ remove_senders: [s] })}>
              <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 14 }}>close</span></button>
          </span>
        ))}
      </div>
    </div>
  )
}

function Security({ config, onSignOut }: Props) {
  const [current, setCurrent] = useState('')
  const [next, setNext] = useState('')
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null)
  const submit = async (e: FormEvent) => {
    e.preventDefault()
    try {
      await api.changePassword(current, next)
      setMessage({ ok: true, text: 'Password changed. Other sessions were signed out.' })
      setCurrent(''); setNext('')
    } catch (err) {
      setMessage({ ok: false, text: err instanceof Error ? err.message : 'Could not change the password' })
    }
  }
  return (
    <div className="settings-section">
      {config?.auth_enabled ? (
        <form onSubmit={submit}>
          {message && <div className={message.ok ? 'form-ok' : 'form-error'}>{message.text}</div>}
          <label className="field"><span>Current password</span>
            <input type="password" value={current} autoComplete="current-password"
                   onChange={e => setCurrent(e.target.value)} required /></label>
          <label className="field"><span>New password (8 characters or more)</span>
            <input type="password" value={next} autoComplete="new-password" minLength={8}
                   onChange={e => setNext(e.target.value)} required /></label>
          <div className="form-actions">
            <button className="btn-secondary" type="button" onClick={onSignOut}>Sign out</button>
            <button className="btn-primary" type="submit">Change password</button>
          </div>
        </form>
      ) : (
        <p className="settings-desc">Authentication is turned off on this server (METOMAIL_AUTH=false).</p>
      )}
      <p className="muted small">metomail {config?.version}</p>
    </div>
  )
}
