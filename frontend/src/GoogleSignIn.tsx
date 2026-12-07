import { useState } from 'react'
import * as api from './api'
import type { Account, OAuthClientConfig } from './api'

/** The Google OAuth client this server uses: entered once, secret never shown again. */
export function GoogleClientSetup({ config, onSaved }: {
  config: OAuthClientConfig | null
  onSaved: (config: OAuthClientConfig) => void
}) {
  const [clientId, setClientId] = useState('')
  const [secret, setSecret] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null)
  const docs = config?.docs ?? 'https://github.com/merttokgozoglu/metomail/blob/main/docs/oauth.md'

  if (config?.source === 'env') {
    return (
      <p className="muted small">
        Client <code>{config.client_id}</code>, set by <code>METOMAIL_GOOGLE_CLIENT_ID</code> on the server.
      </p>
    )
  }

  const save = async () => {
    setBusy(true)
    try {
      const saved = await api.saveGoogleClient(clientId.trim(), secret.trim())
      setClientId('')
      setSecret('')
      setMessage({ ok: true, text: 'Saved' })
      onSaved(saved)
    } catch (err) {
      setMessage({ ok: false, text: err instanceof Error ? err.message : 'Could not save' })
    } finally { setBusy(false) }
  }

  const remove = async () => {
    if (!confirm('Remove the Google OAuth client? Accounts already signed in keep working.')) return
    try { onSaved(await api.removeGoogleClient()) } catch { /* shown on next load */ }
  }

  return (
    <div className="google-client">
      {message && <div className={message.ok ? 'form-ok' : 'form-error'}>{message.text}</div>}
      {config?.configured && (
        <p className="muted small">
          Using client <code>{config.client_id}</code>.{' '}
          <button type="button" className="link-btn inline" onClick={remove}>Remove</button>
        </p>
      )}
      <p className="muted small">
        Google sign-in uses an OAuth client from your own Google Cloud project (type “Desktop app”).{' '}
        <a href={docs} target="_blank" rel="noreferrer">How to create one</a>
      </p>
      <label className="field"><span>Client ID</span>
        <input value={clientId} onChange={e => setClientId(e.target.value)} spellCheck={false}
               placeholder="1234-abc.apps.googleusercontent.com" autoComplete="off" /></label>
      <label className="field"><span>Client secret</span>
        <input type="password" value={secret} onChange={e => setSecret(e.target.value)}
               autoComplete="off" /></label>
      <div className="form-actions">
        <button className="btn-secondary" type="button" disabled={busy || !clientId.trim() || !secret.trim()}
                onClick={save}>
          {config?.configured ? 'Replace client' : 'Save client'}
        </button>
      </div>
    </div>
  )
}

/**
 * "Sign in with Google": for a new account (email) or an existing one (accountId).
 *
 * When the UI is open on localhost, Google sends the browser back here and the
 * app finishes the sign-in on load. Otherwise the person opens Google's page in
 * a new tab (a real link: a window opened after an await is a blocked popup),
 * which ends on an unreachable 127.0.0.1 page whose address they paste below.
 */
export function GoogleSignInButton({ email, name, accountId, label, onDone, onError, primary = true }: {
  email?: string
  name?: string
  accountId?: string
  label?: string
  primary?: boolean
  onDone: (account: Account, created: boolean) => void
  onError: (message: string) => void
}) {
  const [busy, setBusy] = useState(false)
  const [pasteUrl, setPasteUrl] = useState<string | null>(null)
  const [address, setAddress] = useState('')

  const start = async () => {
    setBusy(true)
    try {
      const started = await api.startGoogleSignIn(accountId ? { account_id: accountId } : { email, name })
      if (started.mode === 'redirect') {
        window.location.assign(started.url)
        return
      }
      setPasteUrl(started.url)
    } catch (err) {
      onError(err instanceof Error ? err.message : 'Could not start Google sign-in')
    } finally { setBusy(false) }
  }

  const finish = async () => {
    setBusy(true)
    try {
      const result = await api.completeGoogleSignIn(address.trim())
      setPasteUrl(null)
      setAddress('')
      onDone(result.account, result.created)
    } catch (err) {
      onError(err instanceof Error ? err.message : 'Could not finish Google sign-in')
    } finally { setBusy(false) }
  }

  if (pasteUrl) {
    return (
      <div className="google-paste">
        <ol className="small">
          <li>
            <a href={pasteUrl} target="_blank" rel="noopener noreferrer">Open Google’s sign-in page</a>{' '}
            and allow access.
          </li>
          <li>
            The tab then shows an error page at <code>127.0.0.1</code> — that is expected. Copy that
            page’s whole address from the address bar and paste it here.
          </li>
        </ol>
        <label className="field"><span>Address of the error page</span>
          <input value={address} onChange={e => setAddress(e.target.value)} spellCheck={false}
                 placeholder="http://127.0.0.1:41771/?state=…&code=…" autoFocus /></label>
        <div className="form-actions">
          <button type="button" className="btn-secondary" onClick={() => setPasteUrl(null)}>Cancel</button>
          <button type="button" className="btn-primary" disabled={busy || !address.trim()} onClick={finish}>
            {busy ? 'Checking…' : 'Finish sign-in'}
          </button>
        </div>
      </div>
    )
  }

  return (
    <button type="button" className={`google-btn ${primary ? 'btn-primary' : 'btn-secondary'}`}
            disabled={busy || (!accountId && !email)} onClick={start}>
      <span aria-hidden="true" className="material-icons-outlined">account_circle</span>
      {busy ? 'Opening Google…' : (label ?? 'Sign in with Google')}
    </button>
  )
}
