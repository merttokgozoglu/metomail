import { useEffect, useState, type FormEvent } from 'react'
import * as api from './api'
import type { Account, ImagePolicy, Preferences, ServerConfig } from './api'
import { LANGUAGE_CODES, languageName } from './util'

type Tab = 'general' | 'accounts' | 'images' | 'security'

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
}

export function Settings(props: Props) {
  const [tab, setTab] = useState<Tab>('general')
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
            <span className="material-icons-outlined">close</span>
          </button>
        </div>
        <div className="settings-tabs" role="tablist">
          {tabs.map(([key, icon, label]) => (
            <button key={key} role="tab" aria-selected={tab === key}
                    className={`settings-tab ${tab === key ? 'active' : ''}`} onClick={() => setTab(key)}>
              <span className="material-icons-outlined" style={{ fontSize: 18 }}>{icon}</span>{label}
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
    <button className={`settings-toggle ${on ? 'on' : ''}`} role="switch" aria-checked={on}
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
                  <span className="material-icons-outlined" style={{ fontSize: 14 }}>close</span>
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
  return (
    <div className="settings-section">
      {accounts.map(a => (
        <div key={a.id} className="account-card">
          <button className="account-card-head" onClick={() => setEditing(e => e === a.id ? null : a.id)}>
            <span className="material-icons-outlined">{a.topology === 'allmail' ? 'mark_email_read' : 'mail'}</span>
            <span className="grow">
              <strong>{a.email}</strong>
              <span className="muted small"> · {a.imap.host}{a.status?.state === 'error' ? ' · sync failing' : ''}</span>
            </span>
            <span className="material-icons-outlined">{editing === a.id ? 'expand_less' : 'expand_more'}</span>
          </button>
          {editing === a.id && <AccountEditor account={a} onChanged={onAccountsChanged} />}
        </div>
      ))}
      <button className="settings-add-btn" onClick={onAddAccount}>
        <span className="material-icons-outlined" style={{ fontSize: 18 }}>add</span> Add account
      </button>
    </div>
  )
}

function AccountEditor({ account, onChanged }: { account: Account; onChanged: () => Promise<unknown> }) {
  const [name, setName] = useState(account.name)
  const [signature, setSignature] = useState(account.signature)
  const [password, setPassword] = useState('')
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null)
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
      {message && <div className={message.ok ? 'form-ok' : 'form-error'}>{message.text}</div>}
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
        <label className="field"><span>New password (app password)</span>
          <input type="password" value={password} autoComplete="new-password"
                 onChange={e => setPassword(e.target.value)} /></label>
        <div className="form-actions">
          <button className="btn-secondary" type="button" disabled={busy || !password}
                  onClick={() => save({ password }, 'Password updated and verified').then(() => setPassword(''))}>
            Update password
          </button>
        </div>
      </div>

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

function Images({ onChanged }: { onChanged: () => void }) {
  const [policy, setPolicy] = useState<ImagePolicy | null>(null)
  const [entry, setEntry] = useState('')
  const [error, setError] = useState('')
  useEffect(() => { api.getImagePolicy().then(setPolicy).catch(() => {}) }, [])
  const change = async (c: api.ImagePolicyChange) => {
    try { setPolicy(await api.updateImagePolicy(c)); onChanged(); setError('') }
    catch (e) { setError(e instanceof Error ? e.message : 'Could not save') }
  }
  if (!policy) return <div className="settings-loading">Loading…</div>
  const add = (e: FormEvent) => {
    e.preventDefault()
    const items = entry.split(/[\s,]+/).map(s => s.trim().toLowerCase()).filter(Boolean)
    change({ add_senders: items.filter(i => i.includes('@')), add_domains: items.filter(i => !i.includes('@')) })
    setEntry('')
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
              <span className="material-icons-outlined" style={{ fontSize: 14 }}>close</span></button>
          </span>
        ))}
        {policy.senders.map(s => (
          <span key={s} className="settings-domain-tag">{s}
            <button className="settings-remove-btn" aria-label={`Remove ${s}`}
                    onClick={() => change({ remove_senders: [s] })}>
              <span className="material-icons-outlined" style={{ fontSize: 14 }}>close</span></button>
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
