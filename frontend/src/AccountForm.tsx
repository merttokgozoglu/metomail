import { useEffect, useRef, useState, type FormEvent } from 'react'
import { ApiError, createAccount, createLocalAccount, detectAccount, googleConfig, type Account,
         type OAuthClientConfig, type Security, type Server, type Suggestion } from './api'
import { GoogleClientSetup, GoogleSignInButton } from './GoogleSignIn'

interface Props {
  onCreated: (account: Account) => void
  onCancel?: () => void
  first?: boolean
}

// The server's own message already says what an auth failure needs.
const HINTS: Record<string, string> = {
  network: 'Check the server name and port, and that this machine can reach it.',
  tls: 'The secure connection failed. Check the security setting and port.',
}

/** Bring a message into view when it appears: the form is taller than most
 *  windows, and an error shown at its top while the person is at the Connect
 *  button looked like nothing happened. */
export function useRevealed<T extends HTMLElement>(message: unknown) {
  const ref = useRef<T>(null)
  useEffect(() => {
    if (message) ref.current?.scrollIntoView?.({ block: 'center', behavior: 'smooth' })
  }, [message])
  return ref
}

export function AccountForm(props: Props) {
  // 'local': a local archive, with no server (Tuta exports, old Maildir backups).
  const [kind, setKind] = useState<'imap' | 'local'>('imap')
  // The address typed so far goes along from one form to the other.
  const [email, setEmail] = useState('')
  return kind === 'local'
    ? <LocalArchiveForm {...props} email={email} setEmail={setEmail} onImap={() => setKind('imap')} />
    : <ImapAccountForm {...props} email={email} setEmail={setEmail} onLocal={() => setKind('local')} />
}

interface Address { email: string; setEmail: (email: string) => void }

function ImapAccountForm({ onCreated, onCancel, first, onLocal, email, setEmail }:
  Props & Address & { onLocal: () => void }) {
  const [step, setStep] = useState<'email' | 'details'>('email')
  const [name, setName] = useState('')
  const [password, setPassword] = useState('')
  const [suggestion, setSuggestion] = useState<Suggestion | null>(null)
  const [imap, setImap] = useState<Server | null>(null)
  const [smtp, setSmtp] = useState<Server | null>(null)
  const [smtpPassword, setSmtpPassword] = useState('')
  const [sending, setSending] = useState(true)
  const [advanced, setAdvanced] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<{ message: string; kind: string } | null>(null)
  const errorRef = useRevealed<HTMLDivElement>(error)
  const [google, setGoogle] = useState<OAuthClientConfig | null>(null)
  // 'google' = sign in with Google, 'password' = an (app) password.
  const [method, setMethod] = useState<'google' | 'password' | null>(null)

  useEffect(() => { googleConfig().then(setGoogle).catch(() => {}) }, [])

  const isGoogle = suggestion?.provider === 'gmail'
  // Tuta has no IMAP at all: nothing to sign in to, only a local archive to offer.
  const noImap = suggestion?.provider === 'tuta'
  // With a client configured, Google sign-in comes first for Gmail; without
  // one, an app password does (KARAR-30 O3).
  const chosen = method ?? (isGoogle && google?.configured ? 'google' : 'password')

  const detect = async (e: FormEvent) => {
    e.preventDefault()
    setError(null)
    setBusy(true)
    try {
      const s = await detectAccount(email.trim())
      setSuggestion(s)
      setImap(s.imap)
      setSmtp(s.smtp)
      setAdvanced(!s.known)
      setMethod(null)
      setStep('details')
    } catch (err) {
      setError({ message: err instanceof ApiError ? err.message : 'Something went wrong', kind: '' })
    } finally {
      setBusy(false)
    }
  }

  const connect = async (e: FormEvent) => {
    e.preventDefault()
    // Enter submits a form with one text field even without a button (Tuta).
    if (noImap || !imap || chosen === 'google') return
    setError(null)
    setBusy(true)
    try {
      const account = await createAccount({
        email: email.trim(), name: name.trim(), imap, smtp: sending ? smtp : null, password,
        smtp_password: smtpPassword || null,
      })
      onCreated(account)
    } catch (err) {
      if (err instanceof ApiError) {
        setError({ message: err.message, kind: err.kind })
        // The settings to change are under "Server settings": show them.
        if (err.kind in HINTS) setAdvanced(true)
      } else setError({ message: 'Something went wrong', kind: '' })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="onboarding">
      <form className="onboarding-card" onSubmit={step === 'email' ? detect : connect}>
        <div className="onboarding-head">
          <span aria-hidden="true" className="material-icons-outlined">alternate_email</span>
          <div>
            <h2>{first ? 'Add your first account' : 'Add an account'}</h2>
            <p className="muted">
              {first ? 'metomail keeps a full copy of your mail on this server and syncs ' +
                       'changes both ways. Any IMAP account works.'
                     : 'Any IMAP account works.'}
            </p>
          </div>
        </div>

        {error && (
          <div className="form-error" role="alert" ref={errorRef}>
            <strong>{error.message}</strong>
            {chosen === 'password' && HINTS[error.kind] && <div>{HINTS[error.kind]}</div>}
          </div>
        )}

        <label className="field">
          <span>Email address</span>
          <input type="email" value={email} onChange={e => { setEmail(e.target.value); setStep('email') }}
                 placeholder="you@example.com" autoComplete="email" autoFocus required />
        </label>

        {step === 'details' && suggestion && (
          <>
            <div className={`provider-note ${suggestion.supported ? '' : 'warn'}`}>
              <span aria-hidden="true" className="material-icons-outlined">
                {suggestion.supported ? (suggestion.known ? 'verified' : 'dns') : 'block'}
              </span>
              <div>
                <strong>{suggestion.known ? suggestion.provider_name : 'Your mail server'}</strong>
                {suggestion.note && <div>{suggestion.note}</div>}
                {!suggestion.known && (
                  <div>We guessed the server settings below; check them if connecting fails.</div>
                )}
                {suggestion.provider === 'tuta' && (
                  <button type="button" className="link-btn" onClick={onLocal}>
                    Keep a local archive for Tuta mail
                  </button>
                )}
              </div>
            </div>

            {!noImap && (
              <label className="field">
                <span>Your name <em>(shown to recipients)</em></span>
                <input value={name} onChange={e => setName(e.target.value)} autoComplete="name"
                       placeholder="Ada Lovelace" />
              </label>
            )}

            {!noImap && chosen === 'google' && (
              <div className="google-choice">
                {google?.configured ? (
                  <GoogleSignInButton email={email.trim()} name={name.trim()}
                                      onDone={account => onCreated(account)}
                                      onError={message => setError({ message, kind: '' })} />
                ) : (
                  <GoogleClientSetup config={google} onSaved={setGoogle} />
                )}
                <button type="button" className="link-btn" onClick={() => setMethod('password')}>
                  Use an app password instead
                </button>
              </div>
            )}

            {!noImap && chosen === 'password' && (
              <>
                <label className="field">
                  <span>Password</span>
                  <input type="password" value={password} onChange={e => setPassword(e.target.value)}
                         autoComplete="current-password" autoFocus required />
                </label>
                {google?.configured && (isGoogle || !suggestion.known) && (
                  <button type="button" className="link-btn" onClick={() => setMethod('google')}>
                    {isGoogle ? 'Sign in with Google instead'
                              : 'A Google Workspace address? Sign in with Google'}
                  </button>
                )}
              </>
            )}

            {!noImap && chosen === 'password' && (
              <button type="button" className="link-btn" onClick={() => setAdvanced(a => !a)}>
                <span aria-hidden="true" className="material-icons-outlined">{advanced ? 'expand_less' : 'expand_more'}</span>
                Server settings
              </button>
            )}

            {!noImap && chosen === 'password' && advanced && imap && (
              <div className="server-settings">
                <ServerFields title="Incoming (IMAP)" value={imap} onChange={setImap}
                              defaults={{ ssl: 993, starttls: 143, none: 143 }} />
                <label className="check">
                  <input type="checkbox" checked={sending} onChange={e => setSending(e.target.checked)} />
                  Send mail from this account (SMTP)
                </label>
                {sending && smtp && (
                  <>
                    <ServerFields title="Outgoing (SMTP)" value={smtp} onChange={setSmtp}
                                  defaults={{ ssl: 465, starttls: 587, none: 25 }} />
                    <label className="field">
                      <span>SMTP password <em>(only if different)</em></span>
                      <input type="password" value={smtpPassword} autoComplete="off"
                             onChange={e => setSmtpPassword(e.target.value)} />
                    </label>
                  </>
                )}
              </div>
            )}
          </>
        )}

        <div className="form-actions">
          {onCancel && <button type="button" className="btn-secondary" onClick={onCancel}>Cancel</button>}
          {(step === 'email' || (chosen === 'password' && !noImap)) && (
            <button type="submit" className="btn-primary"
                    disabled={busy || (step === 'details' && suggestion?.supported === false)}>
              {busy ? (step === 'email' ? 'Looking up…' : 'Connecting…')
                    : (step === 'email' ? 'Continue' : 'Connect')}
            </button>
          )}
        </div>
        <p className="muted small">
          Passwords and Google sign-ins are stored on this server only, readable by the metomail
          process, and are used to talk to your mail provider.
        </p>
        <p className="muted small">
          No IMAP, or a server that is gone?{' '}
          <button type="button" className="link-btn inline" onClick={onLocal}>
            Keep a local archive
          </button>{' '}
          for Tuta exports and Maildir backups.
        </p>
      </form>
    </div>
  )
}

/** A mailbox with no server: its mail comes from imports (Tuta's export, Maildir
 *  backups of old servers), and stays on this server only. */
function LocalArchiveForm({ onCreated, onCancel, first, onImap, email, setEmail }:
  Props & Address & { onImap: () => void }) {
  const [name, setName] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const errorRef = useRevealed<HTMLDivElement>(error)

  const create = async (e: FormEvent) => {
    e.preventDefault()
    setError(null)
    setBusy(true)
    try {
      onCreated(await createLocalAccount(email.trim(), name.trim()))
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Something went wrong')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="onboarding">
      <form className="onboarding-card" onSubmit={create}>
        <div className="onboarding-head">
          <span aria-hidden="true" className="material-icons-outlined">inventory_2</span>
          <div>
            <h2>{first ? 'Start with a local archive' : 'Add a local archive'}</h2>
            <p className="muted">
              A mailbox with no mail server: you fill it by importing Tuta&apos;s mail export or
              Maildir backups of old servers (Settings → Accounts → Import mail). Its mail is kept
              on this server only.
            </p>
          </div>
        </div>
        {error && <div className="form-error" role="alert" ref={errorRef}><strong>{error}</strong></div>}
        <label className="field">
          <span>Email address <em>(the archive&apos;s own)</em></span>
          <input type="email" value={email} onChange={e => setEmail(e.target.value)}
                 placeholder="you@tuta.com" autoComplete="email" autoFocus required />
        </label>
        <label className="field">
          <span>Your name</span>
          <input value={name} onChange={e => setName(e.target.value)} autoComplete="name"
                 placeholder="Ada Lovelace" />
        </label>
        <div className="form-actions">
          <button type="button" className="btn-secondary" onClick={onCancel ?? onImap}>
            {onCancel ? 'Cancel' : 'Back'}
          </button>
          <button type="submit" className="btn-primary" disabled={busy}>
            {busy ? 'Creating…' : 'Create archive'}
          </button>
        </div>
        <button type="button" className="link-btn" onClick={onImap}>Add an IMAP account instead</button>
      </form>
    </div>
  )
}

export function ServerFields({ title, value, onChange, defaults }: {
  title: string; value: Server; onChange: (s: Server) => void
  defaults: Record<Security, number>
}) {
  const set = (patch: Partial<Server>) => onChange({ ...value, ...patch })
  return (
    <fieldset className="server-fields">
      <legend>{title}</legend>
      <div className="field-row">
        <label className="field grow">
          <span>Server</span>
          <input value={value.host} onChange={e => set({ host: e.target.value.trim() })}
                 spellCheck={false} required />
        </label>
        <label className="field port">
          <span>Port</span>
          <input type="number" min={1} max={65535} value={value.port}
                 onChange={e => set({ port: Number(e.target.value) })} required />
        </label>
      </div>
      <div className="field-row">
        <label className="field">
          <span>Security</span>
          <select value={value.security}
                  onChange={e => {
                    const security = e.target.value as Security
                    set({ security, port: defaults[security] })
                  }}>
            <option value="ssl">SSL/TLS</option>
            <option value="starttls">STARTTLS</option>
            <option value="none">None (local test servers only)</option>
          </select>
        </label>
        <label className="field grow">
          <span>User name</span>
          <input value={value.username} onChange={e => set({ username: e.target.value })}
                 spellCheck={false} required />
        </label>
      </div>
    </fieldset>
  )
}
