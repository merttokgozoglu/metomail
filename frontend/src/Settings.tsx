import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from 'react'
import * as api from './api'
import type {
  Account, AgentScope, AgentToken, AgentTokenInput, ImagePolicy, OAuthClientConfig, Preferences, ServerConfig,
} from './api'
import { ServerFields, useRevealed } from './AccountForm'
import { GoogleClientSetup, GoogleSignInButton } from './GoogleSignIn'
import { notSyncing } from './SyncProgress'
import { Unsearched } from './Unsearched'
import { LANGUAGE_CODES, formatListDate, languageName } from './util'

export type SettingsTab = 'general' | 'accounts' | 'images' | 'security' | 'agents'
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
  const { onClose } = props
  // A new agent token on screen, or one being made, is shown only once:
  // Escape, a click beside the dialog or another tab asks before it goes.
  const holdingSecret = useRef(false)
  const onHoldingSecret = useCallback((on: boolean) => { holdingSecret.current = on }, [])
  const close = useCallback(() => {
    if (holdingSecret.current && !confirm('Close Settings? The token is not shown again.')) return
    onClose()
  }, [onClose])
  const pick = (key: Tab) => {
    if (key !== tab && holdingSecret.current && !confirm('Leave this tab? The token is not shown again.')) return
    setTab(key)
  }
  useEffect(() => {
    const h = (e: KeyboardEvent) => { if (e.key === 'Escape') close() }
    window.addEventListener('keydown', h)
    return () => window.removeEventListener('keydown', h)
  }, [close])

  const tabs: [Tab, string, string][] = [
    ['general', 'tune', 'General'], ['accounts', 'manage_accounts', 'Accounts'],
    ['images', 'image', 'Images'], ['security', 'lock', 'Security'], ['agents', 'smart_toy', 'Agents'],
  ]
  return (
    <div className="settings-overlay" onClick={e => { if (e.target === e.currentTarget) close() }}>
      <div className="settings-dialog" role="dialog" aria-label="Settings">
        <div className="settings-header">
          <h2>Settings</h2>
          <button className="btn-icon" onClick={close} aria-label="Close">
            <span aria-hidden="true" className="material-icons-outlined">close</span>
          </button>
        </div>
        <div className="settings-tabs" role="tablist">
          {tabs.map(([key, icon, label]) => (
            <button key={key} role="tab" aria-selected={tab === key}
                    className={`settings-tab ${tab === key ? 'active' : ''}`} onClick={() => pick(key)}>
              <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 18 }}>{icon}</span>{label}
            </button>
          ))}
        </div>
        <div className="settings-body">
          {tab === 'general' && <General {...props} />}
          {tab === 'accounts' && <Accounts {...props} />}
          {tab === 'images' && <Images onChanged={props.onAllowedChanged} />}
          {tab === 'security' && <Security {...props} />}
          {/* Asked unless the server says sign-in is off: with /api/config not loaded, a hidden
              field made every create fail as "The password is wrong". */}
          {tab === 'agents' && <Agents askPassword={props.config?.auth_enabled !== false}
                                       sending={props.config?.agents ?? null}
                                       onHoldingSecret={onHoldingSecret} />}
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
            <span aria-hidden="true" className="material-icons-outlined">
              {a.kind === 'local' ? 'inventory_2' : a.topology === 'allmail' ? 'mark_email_read' : 'mail'}
            </span>
            <span className="grow">
              <strong>{a.email}</strong>
              <span className="muted small"> · {a.imap?.host ?? 'local archive'}{a.status?.state === 'error' ? ' · sync failing'
                : a.status?.error_kind === 'partial' ? ` · ${notSyncing(a.status) || 'some messages not syncing'}` : ''}</span>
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

/** What searching finds inside attached documents, and what it cannot. */
function DocumentSearch({ account }: { account: string }) {
  const [found, setFound] = useState<api.Documents | null>(null)
  useEffect(() => {
    let current = true
    api.documents(account).then(d => { if (current) setFound(d) }).catch(() => {})
    return () => { current = false }
  }, [account])
  if (!found) return null
  const { text = 0, scanned = 0, locked = 0, old = 0, toolong = 0, failed = 0 } = found
  const without = [
    scanned && `${scanned.toLocaleString()} without text (scans and other pictures)`,
    locked && `${locked.toLocaleString()} with a password`,
    old && `${old.toLocaleString()} in a format from before 2007 (.doc, .xls, .ppt)`,
    toolong && `${toolong.toLocaleString()} too large or too slow to read`,
    failed && `${failed.toLocaleString()} damaged or not what their name says`,
  ].filter(Boolean)
  return (
    <div className="settings-pref-row">
      <div className="settings-pref-info">
        <div className="settings-pref-label">Search in attached documents</div>
        <div className="settings-pref-hint">
          {found.unreadable ? `Not possible on this server: ${found.unreadable}.`
            : !found.searched ? 'Switched off on this server (METOMAIL_ATTACHMENT_SEARCH).'
            : <>
                {text.toLocaleString()} PDF, Word, Excel, PowerPoint and OpenDocument files can be searched.
                {without.length > 0 && ` Not searched: ${without.join(', ')}.`}
                {found.unsearched && <> Not finished: <Unsearched {...found.unsearched} /></>}
              </>}
        </div>
      </div>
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

  const remove = async (wipe: boolean) => {
    setMessage(null)
    try {
      const { kept } = await api.deleteAccount(account.id, wipe)
      if (kept) alert(`Messages that never reached the mail server were kept on the metomail server, in ${kept}`)
      await onChanged()
    } catch (e) {
      setMessage({ ok: false, text: e instanceof Error ? e.message : 'Could not remove the account' })
    }
  }

  return (
    <form className="account-editor" onSubmit={submit}>
      {message && <div className={message.ok ? 'form-ok' : 'form-error'} ref={messageRef}
                       role={message.ok ? 'status' : 'alert'}>{message.text}</div>}
      <label className="field"><span>Name shown to recipients</span>
        <input value={name} onChange={e => setName(e.target.value)} /></label>
      <label className="field"><span>Signature</span>
        <textarea rows={3} value={signature} onChange={e => setSignature(e.target.value)} /></label>
      {account.kind !== 'local' && (
        <>
          <Row label="Save sent mail to Sent"
               hint="Turn off if your provider files sent mail itself (Gmail does).">
            <Toggle on={account.save_sent} label="Save sent mail"
                    onChange={v => save({ save_sent: v })} />
          </Row>
          <Row label="Sync this account">
            <Toggle on={account.sync_enabled} label="Sync" onChange={v => save({ sync_enabled: v })} />
          </Row>
        </>
      )}
      <DocumentSearch account={account.id} />
      <div className="form-actions">
        <button className="btn-primary" type="submit" disabled={busy}>Save</button>
      </div>

      {!!account.unfiled && (
        <div className="form-error" role="status">
          The mail server refused {account.unfiled === 1 ? 'a message' : `${account.unfiled} messages`} (copies
          of sent mail, or imported mail). Nothing is lost: they are kept on the metomail server, in{' '}
          <code>accounts/{account.id}/outbox/failed</code> in its data directory.
        </div>
      )}

      <ImportPanel account={account} onChanged={onChanged} />

      {account.kind === 'local' ? (
        <div className="settings-subsection">
          <div className="muted small">
            A local archive: no mail server, and its mail is kept on this server only.
            Archiving, moving and deleting change the archive itself.
          </div>
          <div className="form-actions">
            <button className="btn-danger" type="button" onClick={async () => {
              if (!confirm(`Remove the local archive ${account.email} from metomail?`)) return
              const wipe = confirm('Also delete its mail? It exists only on this server and cannot be '
                + 'brought back except by importing it again. Choose Cancel to keep it on disk.')
              await remove(wipe)
            }}>Remove archive</button>
          </div>
        </div>
      ) : (<>
      <div className="settings-subsection">
        {account.auth === 'oauth' ? (
          <>
            <p className="small">
              <span aria-hidden="true" className="material-icons-outlined inline-icon">verified_user</span>
              Signs in with Google as <strong>{account.imap?.username}</strong>. If access was revoked or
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

      {account.auth === 'password' && account.imap && (
        <ServerEditor account={account} server={account.imap} busy={busy}
                      onSave={update => save(update, 'Server settings checked and saved')} />
      )}

      <div className="settings-subsection">
        <div className="muted small">
          IMAP {account.imap?.host}:{account.imap?.port} ({account.imap?.security}) ·
          SMTP {account.smtp ? `${account.smtp.host}:${account.smtp.port}` : 'not configured'} ·
          {account.topology === 'allmail' ? ' Gmail labels' : ' folders'}
        </div>
        <div className="form-actions">
          <button className="btn-danger" type="button" onClick={async () => {
            if (!confirm(`Remove ${account.email} from metomail? Nothing on the mail server is deleted.`)) return
            await remove(confirm('Also delete the local copy of this mailbox? Choose Cancel to keep it on disk.'))
          }}>Remove account</button>
        </div>
      </div>
      </>)}
    </form>
  )
}

const ROLE_NAMES: Record<string, string> = {
  inbox: 'Inbox', sent: 'Sent', drafts: 'Drafts', archive: 'Archive', spam: 'Spam', trash: 'Trash',
}
const KIND_NAMES: Record<api.ImportKind, string> = { tuta: 'Tuta export', maildir: 'Maildir backup' }

/** How an import into an account goes: asked at once, then for as long as the
 *  import or its uploads run. A request that fails (a phone changing networks)
 *  is no answer: the next one asks again. */
function useImportStatus(account: string, onEnd: () => Promise<unknown>) {
  const [report, setReport] = useState<api.ImportReport | null>(null)
  const asked = useRef(0)
  const take = useCallback(async (question: Promise<api.ImportReport>) => {
    const number = ++asked.current
    const answer = await question
    // An answer to an older question says how it was before the import began.
    if (number === asked.current) setReport(answer)
  }, [])

  const running = report?.state === 'running'
  const active = running || !!report?.uploading
  const every = !report || running ? 1000 : active ? 5000 : 0
  useEffect(() => { take(api.importStatus(account)).catch(() => {}) }, [account, take])
  useEffect(() => {
    if (!every) return
    let asking = false
    const timer = setInterval(() => {
      if (asking) return
      asking = true
      take(api.importStatus(account)).catch(() => {}).finally(() => { asking = false })
    }, every)
    return () => clearInterval(timer)
  }, [account, every, take])

  const end = useRef(onEnd)
  useEffect(() => { end.current = onEnd }, [onEnd])
  const before = useRef({ running, active })
  useEffect(() => {
    const { running: ran, active: was } = before.current
    before.current = { running, active }
    if ((ran && !running) || (was && !active)) end.current()
  }, [running, active])
  return { report, running, take }
}

/** How the last import went, by name: the source picked above may be another.
 *  It may go only when all of its mail is in this archive, or on the server. */
function ImportResult({ report }: { report: api.ImportReport }) {
  const { state, uploading = 0, refused = 0 } = report
  if (state === 'idle' && !uploading) return null
  const counts = [
    `${report.imported} imported`, `${report.duplicates} already there`, `${report.skipped} skipped`,
    report.gone && `${report.gone} of those deleted here since`,
    report.unreadable && `${report.unreadable} could not be read`,
    report.failed && `${report.failed} could not be stored`,
    report.unsettled && `${report.unsettled} still being written`,
  ].filter(Boolean).join(', ')
  const bad = state !== 'idle' && (!report.whole || refused > 0)
  return (
    <div className={bad ? 'form-error' : uploading ? 'small' : 'form-ok'} role="status">
      {state !== 'idle' && (
        <div>
          Last import: <strong>{report.source}</strong>
          {!!report.finished && `, ${new Date(report.finished * 1000).toLocaleString()}`}
        </div>
      )}
      {state === 'error' && <div>Import failed: {report.error}</div>}
      {state === 'stopped' && <div>Import stopped after {report.done} of {report.total} messages.</div>}
      {state === 'interrupted' && (
        <div>It was interrupted: metomail restarted, or its command was ended.</div>
      )}
      {state !== 'idle' && <div>{counts}.</div>}
      {!!report.errors?.length && state !== 'idle' && (
        <ul className="import-folders small">{report.errors.map((e, i) => <li key={i}>{e}</li>)}</ul>
      )}
      {uploading > 0 && (
        <div>
          Uploading to the mail server: {uploading} still to go.
          {report.waiting && <> Waiting: {report.waiting}</>}
        </div>
      )}
      {refused > 0 && state !== 'idle' && <div>The mail server refused {refused} imported messages; see above.</div>}
      {state !== 'idle' && !report.whole && (
        <div>Not all of {report.source} is in: keep it. Importing it again adds nothing twice.</div>
      )}
      {!bad && (uploading ? <div>Keep the export until this is through.</div>
        : <div>All mail of {report.source} is {report.queued ? 'on the mail server' : 'in this archive'}.</div>)}
    </div>
  )
}

/** Importing a Tuta export or a Maildir backup the server can read, from its
 *  import folder. Into a local archive the mail is stored at once; into an
 *  IMAP account it is uploaded to the server with the next syncs. */
function ImportPanel({ account, onChanged }: { account: Account; onChanged: () => Promise<unknown> }) {
  const [list, setList] = useState<{ directory: string; sources: api.ImportSource[] } | null>(null)
  const [choice, setChoice] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [starting, setStarting] = useState(false)
  const { report, running, take } = useImportStatus(account.id, onChanged)
  // Open while an import runs and once one has finished, until closed: tied
  // to "running" alone, it folded away the moment the result came in.
  const [open, setOpen] = useState(false)
  useEffect(() => { if (running) setOpen(true) }, [running])

  const load = useCallback(() => {
    setError(null)
    api.importSources()
      .then(r => {
        setList(r)
        setChoice(c => r.sources.some(s => s.name === c && s.kind) ? c : r.sources.find(s => s.kind)?.name ?? '')
      })
      .catch(e => setError(e instanceof Error ? e.message : 'Could not list the import folder'))
  }, [])
  useEffect(load, [load])

  const start = async () => {
    setError(null)
    setStarting(true)
    try {
      await take(api.startImport(account.id, choice))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not start the import')
      take(api.importStatus(account.id)).catch(() => {}) // one may be running already
    } finally {
      setStarting(false)
    }
  }

  const source = list?.sources.find(s => s.name === choice)
  return (
    <details className="settings-subsection import-panel" open={open}
             onToggle={e => setOpen(e.currentTarget.open)}>
      <summary className="settings-subtitle">Import mail</summary>
      <p className="muted small">
        Put a Tuta export (the folder Tuta&apos;s desktop app writes) or a Maildir backup of an old
        server in <code>{list?.directory ?? 'the import folder'}</code> on the metomail server, then
        pick it here. Importing it again adds nothing twice.{' '}
        {account.kind === 'local' ? 'The messages are stored in this archive.'
          : 'The messages are uploaded to your mail server with the next sync.'}
      </p>
      {error && <div className="form-error" role="alert">{error}</div>}
      {list && list.sources.length === 0 && <p className="small">Nothing in the import folder yet.</p>}
      {list && list.sources.length > 0 && (
        <label className="field">
          <span>Source</span>
          <select value={choice} disabled={running} onChange={e => setChoice(e.target.value)}>
            {list.sources.map(s => (
              <option key={s.name} value={s.name} disabled={!s.kind}>
                {s.name} — {s.kind ? `${KIND_NAMES[s.kind]}, ${s.messages} messages` : 'no mail found'}
              </option>
            ))}
          </select>
        </label>
      )}
      {!running && list?.sources.filter(s => s.error).map(s => (
        <p key={s.name} className="muted small">{s.name}: {s.error}</p>
      ))}
      {source?.kind && !running && (<>
        {source.inside && <p className="small">Found in <code>{source.inside}</code>:</p>}
        <ul className="import-folders small">
          {source.folders.map(f => (
            <li key={f.role ?? `/${f.folder}`}>
              {f.label} → {f.role ? ROLE_NAMES[f.role] ?? f.role : `folder “${f.folder}”`} ({f.messages})
            </li>
          ))}
        </ul>
        {!!source.notes?.length && (
          <ul className={`import-folders small${source.complete === false ? ' form-error' : ''}`}>
            {source.notes.map(n => <li key={n}>{n}</li>)}
          </ul>
        )}
      </>)}
      {running && report && (
        <div className="import-progress">
          <progress aria-label="Import progress" max={report.total || 1} value={report.done ?? 0} />
          <span className="small">Importing {report.source}: {report.done} of {report.total}</span>
        </div>
      )}
      {report && !running && <ImportResult report={report} />}
      <div className="form-actions">
        <button type="button" className="btn-secondary" onClick={load} disabled={running}>Refresh</button>
        {running ? (
          <button type="button" className="btn-secondary" onClick={() => api.stopImport(account.id)}>Stop</button>
        ) : (
          <button type="button" className="btn-primary" onClick={start} disabled={!source?.kind || starting}>
            {starting ? 'Starting…' : 'Import'}
          </button>
        )}
      </div>
    </details>
  )
}

/** The account's servers, editable after it was added (the product audit
 *  found no way to fix a port or add sending later). The server checks the
 *  IMAP and SMTP logins before saving. */
function ServerEditor({ account, server, busy, onSave }: {
  account: Account; server: api.Server; busy: boolean; onSave: (update: api.AccountUpdate) => Promise<unknown>
}) {
  const [imap, setImap] = useState<api.Server>(server)
  const [sending, setSending] = useState(!!account.smtp)
  const [smtp, setSmtp] = useState<api.Server>(account.smtp ?? {
    host: `smtp.${account.email.split('@')[1] ?? ''}`, port: 465, security: 'ssl', username: server.username,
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

// --- Agents: access tokens for metomail's MCP endpoint -----------------------

type CreatedToken = { token: string; info: AgentToken }

const EXPIRY: [AgentTokenInput['expires_days'], string][] = [
  [30, '30 days'], [90, '90 days'], [365, '1 year'], [null, 'Never'],
]

/** "Read, organize, drafts": what a token may do, in a fixed order. Reading is always allowed. */
function scopeSummary(scopes: AgentScope[]): string {
  const words: [AgentScope, string][] = [
    ['organize', 'organize'], ['draft', 'drafts'], ['send', 'send'], ['api', 'HTTP API'],
  ]
  return ['Read', ...words.filter(([s]) => scopes.includes(s)).map(([, w]) => w)].join(', ')
}

const day = (seconds: number) =>
  new Date(seconds * 1000).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })

const errorText = (e: unknown, fallback: string) => (e instanceof Error && e.message) || fallback

function Agents({ askPassword, sending, onHoldingSecret }: {
  askPassword: boolean; sending: AgentSending | null; onHoldingSecret: (on: boolean) => void
}) {
  const [tokens, setTokens] = useState<AgentToken[] | null>(null)
  const [created, setCreated] = useState<CreatedToken | null>(null)
  const [creating, setCreating] = useState(false)
  const [revoking, setRevoking] = useState<ReadonlySet<string>>(new Set())
  const [error, setError] = useState('')
  const errorRef = useRevealed<HTMLDivElement>(error)
  const [now] = useState(() => Date.now() / 1000)
  const load = useCallback(() => {
    api.listAgentTokens().then(t => { setTokens(t); setError('') })
      .catch(e => setError(errorText(e, 'Could not load the agent tokens')))
  }, [])
  useEffect(load, [load])

  const holding = created !== null || creating
  useEffect(() => { onHoldingSecret(holding) }, [holding, onHoldingSecret])
  useEffect(() => () => onHoldingSecret(false), [onHoldingSecret])
  // Reloading or closing the browser tab would lose it as well.
  useEffect(() => {
    if (!holding) return
    const warn = (e: BeforeUnloadEvent) => {
      e.preventDefault()
      e.returnValue = ''  // older browsers ask only when this is set
    }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [holding])

  // Focus that would be lost with what held it: after Done, the new form's
  // name; after a revoke, the next row's Revoke, the previous one, or the
  // list's heading.
  const [focusName, setFocusName] = useState(false)
  const heading = useRef<HTMLHeadingElement>(null)
  const list = useRef<HTMLUListElement>(null)
  const [refocus, setRefocus] = useState<number | null>(null)
  useEffect(() => {
    if (refocus === null) return
    setRefocus(null)
    const active = document.activeElement
    if (active && active !== document.body) return  // focus went somewhere else meanwhile
    const buttons = list.current?.querySelectorAll<HTMLButtonElement>('button[data-revoke]')
    ;(buttons?.[refocus] ?? buttons?.[refocus - 1] ?? heading.current)?.focus()
  }, [refocus, tokens])

  const onCreated = (r: CreatedToken) => {
    setCreated(r)
    setError('')
    // A list that never loaded is loaded now, not shown as this token alone.
    if (tokens === null) load()
    else setTokens(t => [r.info, ...(t ?? []).filter(x => x.id !== r.info.id)])
  }

  const revoke = async (t: AgentToken) => {
    if (!confirm(`Revoke "${t.name}" (${t.prefix})? The agent loses access at once.`)) return
    // Taken now: the button loses focus once it is disabled.
    const focused = document.activeElement instanceof HTMLElement && document.activeElement.dataset.revoke === t.id
    const index = sorted?.findIndex(x => x.id === t.id) ?? -1
    setRevoking(s => new Set(s).add(t.id))
    const gone = () => {
      setTokens(ts => ts && ts.filter(x => x.id !== t.id))
      if (focused && index >= 0) setRefocus(index)
      // A secret still on screen would no longer work.
      setCreated(c => c?.info.id === t.id ? null : c)
    }
    try {
      await api.revokeAgentToken(t.id)
      gone()
      setError('')
    } catch (e) {
      // Not found: revoked already, in another tab or window.
      if (e instanceof api.ApiError && e.status === 404) gone()
      else setError(errorText(e, 'Could not revoke the token'))
    } finally {
      setRevoking(s => { const next = new Set(s); next.delete(t.id); return next })
    }
  }

  const sorted = tokens && [...tokens].sort((a, b) => b.created - a.created)
  return (
    <div className="settings-section">
      <p className="settings-desc">
        Agents such as Claude Code, Cursor or Codex can search and read your mail, and do what you
        allow below, through metomail's MCP endpoint. Each agent gets its own token; revoke it here at
        any time.
      </p>
      {error && <div className="form-error" role="alert" ref={errorRef}>{error}</div>}
      {created ? <NewAgentToken {...created} onDone={() => { setCreated(null); setFocusName(true) }} />
               : <AgentTokenForm askPassword={askPassword} sending={sending} onCreated={onCreated} onError={setError}
                                 onBusy={setCreating} focusName={focusName} />}
      <div className="settings-subsection">
        <h3 className="settings-subtitle" ref={heading} tabIndex={-1}>Tokens</h3>
        {sorted === null ? (!error && <div className="settings-loading">Loading…</div>)
          : sorted.length === 0 ? <p className="settings-empty">No agent tokens yet.</p> : (
          <ul className="agent-tokens" ref={list}>
            {sorted.map(t => {
              const expired = t.expires !== null && t.expires <= now
              return (
                <li key={t.id} className="settings-pref-row agent-token">
                  <div className="settings-pref-info">
                    <div className="settings-pref-label">
                      {t.name} <span className="agent-prefix">{t.prefix}…</span>
                    </div>
                    <div className="settings-pref-hint">{scopeSummary(t.scopes)}</div>
                    <dl className="agent-token-facts">
                      <div><dt>Created</dt><dd>{day(t.created)}</dd></div>
                      <div><dt>Last used</dt>
                        <dd>{t.last_used ? formatListDate(t.last_used) : 'Never'}</dd></div>
                      <div><dt>Expires</dt>
                        <dd className={expired ? 'expired' : undefined}>
                          {t.expires === null ? 'Never' : expired ? 'Expired' : day(t.expires)}
                        </dd></div>
                    </dl>
                  </div>
                  <button type="button" className="btn-danger" aria-label={`Revoke ${t.name} (${t.prefix})`}
                          data-revoke={t.id}
                          disabled={revoking.has(t.id)} onClick={() => revoke(t)}>Revoke</button>
                </li>
              )
            })}
          </ul>
        )}
      </div>
    </div>
  )
}

type AgentSending = NonNullable<ServerConfig['agents']>

function AgentTokenForm({ askPassword, sending, onCreated, onError, onBusy, focusName }: {
  askPassword: boolean; sending: AgentSending | null; onCreated: (r: CreatedToken) => void; onError: (text: string) => void
  onBusy: (busy: boolean) => void; focusName: boolean
}) {
  const [name, setName] = useState('')
  const [organize, setOrganize] = useState(true)
  const [draft, setDraft] = useState(true)
  const [send, setSend] = useState(false)
  const sendingOff = sending?.recipients_per_hour === 0
  // Off by default: through /mcp alone an agent gets plain text and no
  // files; the HTTP API also hands out raw messages and sends attachments.
  const [httpApi, setHttpApi] = useState(false)
  const [expires, setExpires] = useState<AgentTokenInput['expires_days']>(90)
  // The login password again: a session left open somewhere must not be
  // enough to hand out a token that outlives it.
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (!name.trim() || (askPassword && !password) || busy) return
    const scopes: AgentTokenInput['scopes'] = []
    if (organize) scopes.push('organize')
    if (draft) scopes.push('draft')
    if (send && !sendingOff) scopes.push('send')
    if (httpApi) scopes.push('api')
    setBusy(true)
    onBusy(true)
    try {
      onCreated(await api.createAgentToken({ name: name.trim(), scopes, expires_days: expires,
                                             ...(askPassword ? { password } : {}) }))
      setPassword('')
    } catch (err) {
      onError(errorText(err, 'Could not create the token'))
    } finally {
      setBusy(false)
      onBusy(false)
    }
  }

  return (
    <form className="agent-form" onSubmit={submit}>
      <h3 className="settings-subtitle">New token</h3>
      <label className="field"><span>Name</span>
        <input value={name} maxLength={64} placeholder="Claude Code on laptop" autoComplete="off" autoFocus={focusName}
               onChange={e => setName(e.target.value)} /></label>
      <fieldset className="agent-scopes">
        <legend>What the agent may do</legend>
        <label className="check fixed">
          <input type="checkbox" checked disabled /> Search and read: always
        </label>
        <label className="check">
          <input type="checkbox" checked={organize} onChange={e => setOrganize(e.target.checked)} />
          Organize: archive, label, mark read, move to Trash or Spam
        </label>
        <label className="check">
          <input type="checkbox" checked={draft} onChange={e => setDraft(e.target.checked)} />
          Write drafts (saved to your Drafts folder)
        </label>
        <label className="check">
          <input type="checkbox" checked={send && !sendingOff} disabled={sendingOff}
                 onChange={e => setSend(e.target.checked)} />
          Send mail as you
        </label>
        {sendingOff && (
          <p className="muted small">Agents may not send on this server
            (<code>METOMAIL_AGENT_RECIPIENTS_PER_HOUR</code> is 0).</p>
        )}
        {send && !sendingOff && (
          <div className="provider-note warn" role="note">
            <span aria-hidden="true" className="material-icons-outlined">warning</span>
            <div>
              An agent that can send can be talked into sending by the mail it reads. Turn this on only
              for an agent you watch.{sending && ` It sends to at most ${sending.recipients_per_hour} people
              an hour, and ${sending.max_recipients} in one message.`}
            </div>
          </div>
        )}
        <label className="check">
          <input type="checkbox" checked={httpApi} onChange={e => setHttpApi(e.target.checked)} />
          Also the HTTP API, for scripts (raw messages, attachments, sending with attachments)
        </label>
      </fieldset>
      <label className="field"><span>Expires</span>
        <select value={expires ?? 'never'}
                onChange={e => setExpires(e.target.value === 'never' ? null
                  : Number(e.target.value) as AgentTokenInput['expires_days'])}>
          {EXPIRY.map(([days, label]) => <option key={label} value={days ?? 'never'}>{label}</option>)}
        </select></label>
      {askPassword && (
        <label className="field"><span>Your metomail password</span>
          <input type="password" value={password} autoComplete="current-password"
                 onChange={e => setPassword(e.target.value)} /></label>
      )}
      <div className="form-actions">
        <button className="btn-primary" type="submit" disabled={busy || !name.trim() || (askPassword && !password)}>
          {busy ? 'Creating…' : 'Create token'}
        </button>
      </div>
    </form>
  )
}

/** The new secret, once, with setups to paste. Done (or leaving the tab) forgets it. */
function NewAgentToken({ token, info, onDone }: CreatedToken & { onDone: () => void }) {
  const url = `${window.location.origin}/mcp`
  // Quoted: zsh reads the brackets of an IPv6 origin (http://[::1]:9700) as a pattern.
  const command = `claude mcp add --transport http metomail "${url}" --header "Authorization: Bearer ${token}"`
  const config = JSON.stringify(
    { mcpServers: { metomail: { type: 'http', url, headers: { Authorization: `Bearer ${token}` } } } }, null, 2)
  const title = useId()
  const once = useId()
  return (
    <section className="agent-new" aria-labelledby={title}>
      <h3 className="settings-subtitle" id={title}>Token for {info.name}</h3>
      <p className="agent-once" id={once}>Copy it now: it is not shown again.</p>
      <Copyable label="Token" copyLabel="Copy token" value={token} describedBy={once} autoFocus />
      <Copyable label="Claude Code" copyLabel="Copy Claude Code command" value={command} block />
      <Copyable label="JSON (for clients configured with a URL and headers, such as a project's .mcp.json)"
                copyLabel="Copy JSON configuration" value={config} block />
      <p className="muted small">Codex, Claude Desktop and others: see docs/agents.md.</p>
      <div className="form-actions">
        <button className="btn-primary" type="button" onClick={onDone}>Done</button>
      </div>
    </section>
  )
}

/** A value with a Copy button. Without the clipboard (it needs https or
 *  localhost), the button selects the text for Ctrl+C instead. */
function Copyable({ label, copyLabel, value, block = false, describedBy, autoFocus = false }: {
  label: string; copyLabel: string; value: string; block?: boolean; describedBy?: string; autoFocus?: boolean
}) {
  const id = useId()
  const field = useRef<HTMLInputElement & HTMLTextAreaElement>(null)
  const [note, setNote] = useState('')
  useEffect(() => {
    if (note !== 'Copied') return
    const t = setTimeout(() => setNote(''), 3000)
    return () => clearTimeout(t)
  }, [note])

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(value)
      setNote('Copied')
    } catch {
      field.current?.focus()
      field.current?.select()
      setNote('Selected: press Ctrl+C or ⌘C to copy')
    }
  }

  return (
    <div className="agent-copy">
      <label className="agent-copy-label" htmlFor={id}>{label}</label>
      <div className="agent-copy-row">
        {block ? <textarea ref={field} id={id} value={value} readOnly spellCheck={false} aria-describedby={describedBy}
                           rows={Math.max(3, value.split('\n').length)} />
               : <input ref={field} id={id} value={value} readOnly spellCheck={false} autoFocus={autoFocus}
                        aria-describedby={describedBy} onFocus={e => e.currentTarget.select()} />}
        <button type="button" className="btn-secondary" aria-label={copyLabel} onClick={copy}>Copy</button>
      </div>
      <div className="agent-copy-note muted small" role="status">{note}</div>
    </div>
  )
}
