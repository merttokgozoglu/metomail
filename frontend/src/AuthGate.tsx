import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { ApiError, authStatus, login, setUnauthorizedHandler, setup } from './api'
import App from './App'

type State = 'loading' | 'setup' | 'login' | 'app' | 'offline'

export function AuthGate() {
  const [state, setState] = useState<State>('loading')

  const check = useCallback(async () => {
    try {
      const s = await authStatus()
      if (!s.auth_required || s.authenticated) setState('app')
      else setState(s.setup_required ? 'setup' : 'login')
    } catch {
      setState('offline')
    }
  }, [])

  useEffect(() => {
    check()
    setUnauthorizedHandler(() => setState('login'))
  }, [check])

  if (state === 'loading') {
    return (
      <div className="login-page">
        <span className="material-icons-outlined spin" style={{ fontSize: 32, color: 'var(--accent)' }}>sync</span>
      </div>
    )
  }
  if (state === 'offline') {
    return (
      <AuthCard subtitle="Cannot reach the metomail server.">
        <button className="login-btn" onClick={check}>Try again</button>
      </AuthCard>
    )
  }
  if (state === 'setup') return <Setup onDone={() => setState('app')} />
  if (state === 'login') return <Login onDone={() => setState('app')} />
  return <App onSignedOut={() => setState('login')} />
}

function AuthCard({ subtitle, children, onSubmit }: {
  subtitle: string; children: React.ReactNode; onSubmit?: (e: FormEvent) => void
}) {
  return (
    <div className="login-page">
      <form className="login-card" onSubmit={onSubmit ?? (e => e.preventDefault())}>
        <div className="login-logo">
          <span className="material-icons-outlined login-logo-icon">mail</span>
          <span className="login-logo-text">metomail</span>
        </div>
        <p className="login-subtitle">{subtitle}</p>
        {children}
      </form>
    </div>
  )
}

function PasswordField({ value, onChange, placeholder, autoComplete, autoFocus }: {
  value: string; onChange: (v: string) => void; placeholder: string
  autoComplete: string; autoFocus?: boolean
}) {
  return (
    <div className="login-field">
      <span className="material-icons-outlined login-field-icon">lock</span>
      <input type="password" placeholder={placeholder} value={value} autoComplete={autoComplete}
             onChange={e => onChange(e.target.value)} autoFocus={autoFocus} required />
    </div>
  )
}

function Setup({ onDone }: { onDone: () => void }) {
  const [token, setToken] = useState('')
  const [password, setPassword] = useState('')
  const [repeat, setRepeat] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (password.length < 8) return setError('Use at least 8 characters.')
    if (password !== repeat) return setError('The passwords do not match.')
    setBusy(true)
    setError('')
    try {
      await setup(token.trim(), password)
      onDone()
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Setup failed')
    } finally {
      setBusy(false)
    }
  }

  return (
    <AuthCard subtitle="Welcome. Choose the password that protects this mailbox." onSubmit={submit}>
      {error && <div className="login-error">{error}</div>}
      <p className="login-hint">
        Enter the setup code printed in the server log
        (<code>docker compose logs metomail</code>).
      </p>
      <div className="login-field">
        <span className="material-icons-outlined login-field-icon">key</span>
        <input placeholder="Setup code" value={token} onChange={e => setToken(e.target.value)}
               autoComplete="one-time-code" autoFocus required spellCheck={false} />
      </div>
      <PasswordField value={password} onChange={setPassword} placeholder="New password"
                     autoComplete="new-password" />
      <PasswordField value={repeat} onChange={setRepeat} placeholder="Repeat password"
                     autoComplete="new-password" />
      <button className="login-btn" type="submit" disabled={busy}>
        {busy ? 'Saving…' : 'Continue'}
      </button>
    </AuthCard>
  )
}

function Login({ onDone }: { onDone: () => void }) {
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    setBusy(true)
    setError('')
    try {
      await login(password)
      onDone()
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Sign-in failed')
    } finally {
      setBusy(false)
    }
  }

  return (
    <AuthCard subtitle="Sign in to your mail" onSubmit={submit}>
      {error && <div className="login-error">{error}</div>}
      <PasswordField value={password} onChange={setPassword} placeholder="Password"
                     autoComplete="current-password" autoFocus />
      <button className="login-btn" type="submit" disabled={busy}>
        {busy ? 'Signing in…' : 'Sign in'}
      </button>
    </AuthCard>
  )
}
