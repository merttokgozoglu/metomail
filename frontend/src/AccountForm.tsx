import { useState, type FormEvent } from 'react'
import { ApiError, createAccount, detectAccount, type Account, type Security, type Server,
         type Suggestion } from './api'

interface Props {
  onCreated: (account: Account) => void
  onCancel?: () => void
  first?: boolean
}

const HINTS: Record<string, string> = {
  auth: 'Check the password. Gmail, iCloud, Yahoo and Fastmail require an app password ' +
        'instead of your normal one.',
  network: 'Check the server name and port, and that this machine can reach it.',
  tls: 'The secure connection failed. Check the security setting and port.',
}

export function AccountForm({ onCreated, onCancel, first }: Props) {
  const [step, setStep] = useState<'email' | 'details'>('email')
  const [email, setEmail] = useState('')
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
      setStep('details')
    } catch (err) {
      setError({ message: err instanceof ApiError ? err.message : 'Something went wrong', kind: '' })
    } finally {
      setBusy(false)
    }
  }

  const connect = async (e: FormEvent) => {
    e.preventDefault()
    if (!imap) return
    setError(null)
    setBusy(true)
    try {
      const account = await createAccount({
        email: email.trim(), name: name.trim(), imap, smtp: sending ? smtp : null, password,
        smtp_password: smtpPassword || null,
      })
      onCreated(account)
    } catch (err) {
      if (err instanceof ApiError) setError({ message: err.message, kind: err.kind })
      else setError({ message: 'Something went wrong', kind: '' })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="onboarding">
      <form className="onboarding-card" onSubmit={step === 'email' ? detect : connect}>
        <div className="onboarding-head">
          <span className="material-icons-outlined">alternate_email</span>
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
          <div className="form-error" role="alert">
            <strong>{error.message}</strong>
            {HINTS[error.kind] && <div>{HINTS[error.kind]}</div>}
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
              <span className="material-icons-outlined">
                {suggestion.supported ? (suggestion.known ? 'verified' : 'dns') : 'block'}
              </span>
              <div>
                <strong>{suggestion.known ? suggestion.provider_name : 'Your mail server'}</strong>
                {suggestion.note && <div>{suggestion.note}</div>}
                {!suggestion.known && (
                  <div>We guessed the server settings below; check them if connecting fails.</div>
                )}
              </div>
            </div>

            <label className="field">
              <span>Your name <em>(shown to recipients)</em></span>
              <input value={name} onChange={e => setName(e.target.value)} autoComplete="name"
                     placeholder="Ada Lovelace" />
            </label>

            <label className="field">
              <span>Password</span>
              <input type="password" value={password} onChange={e => setPassword(e.target.value)}
                     autoComplete="current-password" autoFocus required />
            </label>

            <button type="button" className="link-btn" onClick={() => setAdvanced(a => !a)}>
              <span className="material-icons-outlined">{advanced ? 'expand_less' : 'expand_more'}</span>
              Server settings
            </button>

            {advanced && imap && (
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
          <button type="submit" className="btn-primary"
                  disabled={busy || (step === 'details' && suggestion?.supported === false)}>
            {busy ? (step === 'email' ? 'Looking up…' : 'Connecting…')
                  : (step === 'email' ? 'Continue' : 'Connect')}
          </button>
        </div>
        <p className="muted small">
          Passwords are stored on this server only, readable by the metomail process, and are
          used to talk to your mail provider.
        </p>
      </form>
    </div>
  )
}

function ServerFields({ title, value, onChange, defaults }: {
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
