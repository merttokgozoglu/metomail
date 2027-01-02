// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AccountForm } from './AccountForm'
import type { Account } from './api'
import { Settings } from './Settings'

const scrolled: Element[] = []
beforeEach(() => {
  scrolled.length = 0
  // jsdom has no layout; record which element was brought into view.
  Element.prototype.scrollIntoView = function (this: Element) { scrolled.push(this) }
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

/** A fake API: "METHOD path" or path → [status, body]. */
function api(routes: Record<string, [number, unknown]>) {
  const calls: { method: string; path: string; body: unknown }[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = input.replace(/^\/api/, '')
    const method = init?.method ?? 'GET'
    calls.push({ method, path, body: init?.body ? JSON.parse(init.body as string) : undefined })
    const route = routes[`${method} ${path}`] ?? routes[path]
    return route ? json(route[1], route[0]) : json({ detail: 'not found' }, 404)
  }))
  return calls
}

const FASTMAIL = {
  provider: 'fastmail', provider_name: 'Fastmail', note: '', supported: true, known: true,
  imap: { host: 'imap.fastmail.com', port: 993, security: 'ssl', username: 'd-me@fastmail.com' },
  smtp: { host: 'smtp.fastmail.com', port: 465, security: 'ssl', username: 'd-me@fastmail.com' },
}
const TLS_ERROR = { detail: { message: 'The incoming (IMAP) server imap.fastmail.com:993 does not speak SSL/TLS on port 993.', kind: 'tls' } }

describe('AccountForm errors', () => {
  it('brings a connection error into view and shows the server settings to fix', async () => {
    api({
      '/oauth': [200, { google: { configured: false, client_id: '', source: null, docs: '' } }],
      '/accounts/detect': [200, FASTMAIL],
      'POST /accounts': [422, TLS_ERROR],
    })
    render(<AccountForm onCreated={() => {}} first />)
    fireEvent.change(screen.getByPlaceholderText('you@example.com'), { target: { value: 'd-me@fastmail.com' } })
    fireEvent.click(screen.getByText('Continue'))
    await screen.findByText('Fastmail')
    // A known provider: the server settings start folded away.
    expect(screen.queryByText('Incoming (IMAP)')).toBeNull()
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'app-password' } })
    fireEvent.click(screen.getByText('Connect'))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('does not speak SSL/TLS')
    // The error sits at the top of a form taller than the window: it was
    // shown out of view (measured at y = -245 in an 800-pixel window).
    await waitFor(() => expect(scrolled).toContain(alert))
    expect(screen.getByText('Incoming (IMAP)')).toBeTruthy()
  })
})

const ACCOUNT = {
  id: 'd-me', email: 'd-me@example.test', name: '', signature: '', provider: 'generic', auth: 'password',
  topology: 'folders', roles: {}, separator: '/', gmail_labels: false, sync_enabled: true, save_sent: true,
  imap: { host: 'imap.example.test', port: 993, security: 'ssl', username: 'd-me' },
  smtp: null, created: 0, status: { state: 'idle' },
} as unknown as Account

function settings(tab: 'accounts' | 'images') {
  return render(<Settings accounts={[ACCOUNT]} config={null} prefs={null} onPrefs={() => {}}
                          onAccountsChanged={async () => {}} onAllowedChanged={() => {}}
                          onAddAccount={() => {}} onSignOut={() => {}} onClose={() => {}} initialTab={tab} />)
}

describe('Settings', () => {
  it('brings the result of an account change into view', async () => {
    api({
      '/oauth': [200, { google: { configured: false, client_id: '', source: null, docs: '' } }],
      'PATCH /accounts/d-me': [422, { detail: { message: 'Login failed.', kind: 'auth' } }],
    })
    settings('accounts')
    fireEvent.change(screen.getByLabelText('New password'), { target: { value: 'wrong' } })
    fireEvent.click(screen.getByText('Update password'))
    const alert = await screen.findByText('Login failed.')
    // The message is at the top of the editor, the button far below it.
    await waitFor(() => expect(scrolled).toContain(alert))
  })

  it('says what can be searched in attached documents, and what cannot', async () => {
    const counts = { text: 5100, scanned: 790, locked: 12, old: 3, toolong: 1, failed: 0 }
    const shown = async (answer: object) => {
      api({
        '/oauth': [200, { google: { configured: false, client_id: '', source: null, docs: '' } }],
        '/accounts/d-me/documents': [200, { searched: true, unreadable: '', unsearched: null, ...answer }],
      })
      settings('accounts')
      const label = await screen.findByText('Search in attached documents')
      const text = label.nextElementSibling?.textContent ?? ''
      cleanup()
      return text
    }
    const n = (x: number) => x.toLocaleString()
    const done = await shown(counts)
    expect(done).toMatch(new RegExp(`^${n(5100)} PDF, Word`))
    expect(done).toContain(`Not searched: ${n(790)} without text (scans and other pictures), 12 with a password, `
      + '3 in a format from before 2007 (.doc, .xls, .ppt), 1 too large or too slow to read.')
    expect(done).not.toContain('damaged')
    expect(done).not.toContain('Not finished')
    expect(await shown({ ...counts, unsearched: { left: 1200, total: 6000, stopped: '' } }))
      .toContain(`Not finished: ${n(1200)} of ${n(6000)} messages with documents are still to be read`)
    expect(await shown({ searched: false })).toContain('Switched off')
    expect(await shown({ searched: false, unreadable: 'pypdfium2 is not installed' }))
      .toBe('Not possible on this server: pypdfium2 is not installed.')
  })

  it('keeps a refused image allow-list entry for correcting', async () => {
    const policy = { groups: {}, group_info: {}, domains: [], senders: [] }
    const calls = api({
      'GET /image-policy': [200, policy],
      'POST /image-policy': [400, { detail: 'Not a domain name: exa_mple' }],
    })
    settings('images')
    const input = await screen.findByPlaceholderText(/example\.com/)
    fireEvent.change(input, { target: { value: 'exa_mple' } })
    fireEvent.click(screen.getByText('Allow'))
    await screen.findByText('Not a domain name: exa_mple')
    expect((input as HTMLInputElement).value).toBe('exa_mple')
    expect(calls.filter(c => c.method === 'POST')[0].body).toEqual({ add_senders: [], add_domains: ['exa_mple'] })
  })
})
