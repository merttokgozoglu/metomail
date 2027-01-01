// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AccountForm } from './AccountForm'
import { googleReturn, type Account } from './api'
import { GoogleSignInButton } from './GoogleSignIn'
import { Settings } from './Settings'
import { SyncBanner } from './SyncProgress'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

const GMAIL = {
  provider: 'gmail', provider_name: 'Gmail', note: '', supported: true, known: true,
  imap: { host: 'imap.gmail.com', port: 993, security: 'ssl', username: 'me@gmail.com' },
  smtp: { host: 'smtp.gmail.com', port: 465, security: 'ssl', username: 'me@gmail.com' },
}

/** A fake API: path → response body; records requests. */
function api(routes: Record<string, unknown>) {
  const calls: { path: string; body: unknown }[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = input.replace(/^\/api/, '')
    calls.push({ path, body: init?.body ? JSON.parse(init.body as string) : undefined })
    return path in routes ? json(routes[path]) : json({ detail: 'not found' }, 404)
  }))
  return calls
}

const config = (configured: boolean) => ({
  configured, client_id: configured ? 'cid' : '', source: configured ? 'file' : null, docs: 'https://docs',
})

async function detect(email: string) {
  fireEvent.change(screen.getByPlaceholderText('you@example.com'), { target: { value: email } })
  fireEvent.click(screen.getByText('Continue'))
  await screen.findByText('Gmail')
}

describe('googleReturn', () => {
  it('recognises the address Google sends the browser back to', () => {
    const at = (search: string) => ({ search, href: `http://localhost:9700/${search}` })
    expect(googleReturn(at('?state=s&code=c'))).toBe('http://localhost:9700/?state=s&code=c')
    expect(googleReturn(at('?state=s&error=access_denied'))).toBe('http://localhost:9700/?state=s&error=access_denied')
    expect(googleReturn(at('?code=c'))).toBeNull()
    expect(googleReturn(at(''))).toBeNull()
  })
})

describe('AccountForm and Google sign-in', () => {
  it('puts Google sign-in first for Gmail when a client is configured', async () => {
    api({ '/oauth': { google: config(true) }, '/accounts/detect': GMAIL })
    render(<AccountForm onCreated={() => {}} />)
    await detect('me@gmail.com')
    expect(screen.getByText('Sign in with Google')).toBeTruthy()
    expect(screen.queryByText('Password')).toBeNull()
    expect(screen.queryByText('Connect')).toBeNull()
    fireEvent.click(screen.getByText('Use an app password instead'))
    expect(screen.getByText('Password')).toBeTruthy()
    expect(screen.getByText('Connect')).toBeTruthy()
  })

  it('without a client, the app password is the only path (Google sign-in is experimental)', async () => {
    api({ '/oauth': { google: config(false) }, '/accounts/detect': GMAIL })
    render(<AccountForm onCreated={() => {}} />)
    await detect('me@gmail.com')
    expect(screen.getByText('Password')).toBeTruthy()
    expect(screen.queryByText('Sign in with Google instead')).toBeNull()
    expect(screen.queryByText('Client ID')).toBeNull()
  })
})

describe('GoogleSignInButton', () => {
  it('asks for the pasted address when the UI is not on localhost', async () => {
    const calls = api({
      '/oauth/google/start': { url: 'https://accounts.google.com/o/oauth2/v2/auth?x', mode: 'paste',
                               redirect_uri: 'http://127.0.0.1:41771/' },
      '/oauth/google/complete': { account: { id: 'me-gmail', email: 'me@gmail.com' }, created: true },
    })
    const open = vi.fn()
    vi.stubGlobal('open', open)
    const onDone = vi.fn()
    render(<GoogleSignInButton email="me@gmail.com" name="Me" onDone={onDone} onError={() => {}} />)
    fireEvent.click(screen.getByText('Sign in with Google'))
    const input = await screen.findByPlaceholderText(/127\.0\.0\.1/)
    // A link the person clicks, not a popup opened after an await (blocked).
    expect(open).not.toHaveBeenCalled()
    const link = screen.getByText('Open Google’s sign-in page') as HTMLAnchorElement
    expect(link.href).toBe('https://accounts.google.com/o/oauth2/v2/auth?x')
    expect(link.target).toBe('_blank')
    expect(link.rel).toContain('noopener')
    fireEvent.change(input, { target: { value: ' http://127.0.0.1:41771/?state=s&code=c ' } })
    fireEvent.click(screen.getByText('Finish sign-in'))
    await waitFor(() => expect(onDone).toHaveBeenCalled())
    expect(calls.map(c => c.path)).toEqual(['/oauth/google/start', '/oauth/google/complete'])
    expect(calls[0].body).toEqual({ email: 'me@gmail.com', name: 'Me' })
    expect(calls[1].body).toEqual({ url: 'http://127.0.0.1:41771/?state=s&code=c' })
  })
})

describe('Fixing a sign-in error', () => {
  const failing = { state: 'error', phase: '', folder: '', pulled: 0, remote_total: 0, elapsed_seconds: 0,
                    last_success: 0, error: 'Sign in with Google again', error_kind: 'auth',
                    rate_limited: false, pending: 0, step: 0, steps: 0, percent: null, percent_of: '',
                    eta_seconds: null, done: 0, total: 0, downloading: 0, resumes_in: 0 } as const
  const account = (auth: 'password' | 'oauth') => ({ id: 'a', email: 'me@gmail.com', auth }) as unknown as Account

  it('names the fix for the way the account signs in', () => {
    const onFix = vi.fn()
    render(<SyncBanner status={failing} account={account('oauth')} hasMail onFix={onFix} />)
    fireEvent.click(screen.getByText('Sign in again'))
    expect(onFix).toHaveBeenCalled()
    cleanup()
    render(<SyncBanner status={failing} account={account('password')} hasMail onFix={onFix} />)
    expect(screen.getByText('Update password')).toBeTruthy()
  })

  it('opens Settings where the fix is', () => {
    api({ '/oauth': { google: config(false) } })
    render(<Settings accounts={[]} config={null} prefs={null} onPrefs={() => {}}
                     onAccountsChanged={async () => {}} onAllowedChanged={() => {}} onAddAccount={() => {}}
                     onSignOut={() => {}} onClose={() => {}} initialTab="accounts" />)
    expect(screen.getByRole('tab', { name: /Accounts/ }).getAttribute('aria-selected')).toBe('true')
    expect(screen.getByText('Add account')).toBeTruthy()
  })
})

describe('AddressInput', () => {
  it('suggests people and takes the chosen one into the list', async () => {
    const { AddressInput, withSuggestion } = await import('./AddressInput')
    expect(withSuggestion('ada@x.test, pri', { name: 'Priya N', address: 'priya@l.test' }))
      .toBe('ada@x.test, Priya N <priya@l.test>, ')
    expect(withSuggestion('pri', { name: '', address: 'priya@l.test' })).toBe('priya@l.test, ')
    const calls = api({ '/accounts/a/addresses?q=pri': { addresses: [
      { name: 'Priya N', address: 'priya@l.test' }, { name: '', address: 'pritam@e.test' }] } })
    let value = ''
    const onChange = vi.fn((v: string) => { value = v })
    const { rerender } = render(<AddressInput id="to" account="a" value="" onChange={onChange} />)
    rerender(<AddressInput id="to" account="a" value="pri" onChange={onChange} />)
    const option = await screen.findByText('Priya N')
    expect(calls.map(c => c.path)).toEqual(['/accounts/a/addresses?q=pri'])
    const input = screen.getByRole('combobox')
    expect(input.getAttribute('aria-expanded')).toBe('true')
    fireEvent.keyDown(input, { key: 'ArrowDown' })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(value).toBe('pritam@e.test, ')
    expect(option).toBeTruthy()
  })
})
