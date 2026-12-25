// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AccountForm } from './AccountForm'
import type { Account } from './api'
import { Settings } from './Settings'
import { Sidebar } from './Sidebar'

beforeEach(() => {
  Element.prototype.scrollIntoView = function () {}
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

/** A fake API: "METHOD path" or path → [status, body], or a list answered in turn. */
function api(routes: Record<string, [number, unknown] | [number, unknown][]>) {
  const calls: { method: string; path: string; body: unknown }[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = input.replace(/^\/api/, '')
    const method = init?.method ?? 'GET'
    calls.push({ method, path, body: init?.body ? JSON.parse(init.body as string) : undefined })
    const route = routes[`${method} ${path}`] ?? routes[path]
    if (!route) return json({ detail: 'not found' }, 404)
    // A list is answered in turn, its last answer from then on.
    const turns = Array.isArray(route[0]) ? route as [number, unknown][] : [route as [number, unknown]]
    const [status, body] = turns.length > 1 ? turns.shift()! : turns[0]
    return json(body, status)
  }))
  return calls
}

const LOCAL = {
  id: 'me-tuta', email: 'me@tuta.com', name: 'Me', signature: '', provider: 'local', auth: 'password',
  kind: 'local', topology: 'folders', separator: '/', gmail_labels: false, sync_enabled: true,
  save_sent: false, imap: null, smtp: null, created: 0, status: { state: 'idle' },
  roles: { inbox: 'INBOX', sent: 'Sent', drafts: 'Drafts', trash: 'Trash', spam: 'Spam', archive: 'Archive' },
} as unknown as Account

const IMAP = {
  ...LOCAL, id: 'work', email: 'me@work.test', provider: 'generic', kind: 'imap', save_sent: true,
  imap: { host: 'imap.work.test', port: 993, security: 'ssl', username: 'me' },
} as unknown as Account

const SOURCES = {
  directory: '/data/import',
  sources: [
    { name: 'empty', kind: null, messages: 0, folders: [] },
    {
      name: 'tuta', kind: 'tuta', messages: 7,
      folders: [
        { label: 'Gelen Kutusu', role: 'inbox', folder: null, messages: 5 },
        { label: 'Projeler', role: null, folder: 'Projeler', messages: 2 },
      ],
    },
  ],
}

function settings(account: Account) {
  return render(<Settings accounts={[account]} config={null} prefs={null} onPrefs={() => {}}
                          onAccountsChanged={async () => {}} onAllowedChanged={() => {}}
                          onAddAccount={() => {}} onSignOut={() => {}} onClose={() => {}}
                          initialTab="accounts" />)
}

describe('Local archive', () => {
  it('is offered for a Tuta address, which has no IMAP', async () => {
    const calls = api({
      '/oauth': [200, { google: { configured: false, client_id: '', source: null, docs: '' } }],
      '/accounts/detect': [200, {
        provider: 'tuta', provider_name: 'Tuta', supported: false, known: true,
        note: 'Tuta offers no IMAP. Keep a local archive instead.',
        imap: { host: '', port: 993, security: 'ssl', username: 'me@tuta.com' },
        smtp: { host: '', port: 465, security: 'ssl', username: 'me@tuta.com' },
      }],
      'POST /accounts/local': [201, LOCAL],
    })
    const created = vi.fn()
    render(<AccountForm onCreated={created} first />)
    fireEvent.change(screen.getByPlaceholderText('you@example.com'), { target: { value: 'me@tuta.com' } })
    fireEvent.click(screen.getByText('Continue'))
    await screen.findByText('Keep a local archive for Tuta mail')
    // Nothing to sign in to at Tuta.
    expect(screen.queryByLabelText('Password')).toBeNull()
    expect(screen.queryByText('Connect')).toBeNull()
    // Enter still submits a form with one text field: it must not try to connect.
    fireEvent.submit(screen.getByPlaceholderText('you@example.com').closest('form')!)
    await act(async () => {})
    expect(calls.some(c => c.path === '/accounts')).toBe(false)
    expect(screen.queryByRole('alert')).toBeNull()
    fireEvent.click(screen.getByText('Keep a local archive for Tuta mail'))
    // The address typed already comes along.
    expect((screen.getByPlaceholderText('you@tuta.com') as HTMLInputElement).value).toBe('me@tuta.com')
    fireEvent.change(screen.getByPlaceholderText('Ada Lovelace'), { target: { value: 'Me' } })
    fireEvent.click(screen.getByText('Create archive'))
    await waitFor(() => expect(created).toHaveBeenCalledWith(LOCAL))
    expect(calls.find(c => c.path === '/accounts/local')?.body).toEqual({ email: 'me@tuta.com', name: 'Me' })
  })

  it('shows no server settings, and warns that removing it can delete its only copy', async () => {
    api({ '/import/sources': [200, SOURCES], '/accounts/me-tuta/import': [200, { state: 'idle' }] })
    settings(LOCAL)
    expect(await screen.findByText(/no mail server, and its mail is kept on this server only/)).toBeTruthy()
    expect(screen.queryByText('Update password')).toBeNull()
    expect(screen.queryByText('Sync this account')).toBeNull()
    expect(screen.getAllByText(/local archive/).length).toBeGreaterThan(0)
    const asked: string[] = []
    vi.stubGlobal('confirm', (q: string) => { asked.push(q); return false })
    fireEvent.click(screen.getByText('Remove archive'))
    expect(asked[0]).toContain('Remove the local archive me@tuta.com')
  })
})

describe('Import mail', () => {
  it('imports a source from the import folder and shows how it went', async () => {
    const calls = api({
      '/import/sources': [200, SOURCES],
      'GET /accounts/me-tuta/import': [
        [200, { state: 'idle' }],
        [200, { state: 'done', source: 'tuta', total: 7, done: 7, imported: 6, duplicates: 1, skipped: 0, queued: false, whole: true }],
      ],
      'POST /accounts/me-tuta/import': [202, { state: 'running', source: 'tuta', total: 7, done: 0 }],
    })
    settings(LOCAL)
    fireEvent.click(await screen.findByText('Import mail'))
    expect(await screen.findByText('Gelen Kutusu → Inbox (5)')).toBeTruthy()
    expect(screen.getByText('Projeler → folder “Projeler” (2)')).toBeTruthy()
    expect(screen.getByText('/data/import')).toBeTruthy()
    // A folder with no mail in it cannot be picked.
    expect((screen.getByRole('option', { name: /empty/ }) as HTMLOptionElement).disabled).toBe(true)
    fireEvent.click(screen.getByText('Import'))
    expect(await screen.findByText('Importing tuta: 0 of 7')).toBeTruthy()
    expect(calls.find(c => c.method === 'POST' && c.path === '/accounts/me-tuta/import')?.body)
      .toEqual({ source: 'tuta' })
    expect(await screen.findByText('6 imported, 1 already there, 0 skipped.', {}, { timeout: 3000 })).toBeTruthy()
    expect(screen.getByText('All mail of tuta is in this archive.').closest('.form-ok')).toBeTruthy()
    // The result stays in view: the section does not fold away when the import ends.
    expect((screen.getByText('Import mail').closest('details') as HTMLDetailsElement).open).toBe(true)
  })

  const DONE = { state: 'done', source: 'tuta', total: 7, done: 7, imported: 7, duplicates: 0, skipped: 0,
                 queued: true, whole: true, uploading: 0, refused: 0, waiting: '', errors: [] }
  const showing = async (report: object, account = IMAP) => {
    api({ '/import/sources': [200, SOURCES], [`/accounts/${account.id}/import`]: [200, report] })
    settings(account)
    await screen.findByText('Import mail')
    await act(async () => {})
  }

  it('follows an import into an IMAP account until the mail server has it all', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    api({
      '/import/sources': [200, SOURCES],
      '/accounts/work/import': [
        [200, { ...DONE, uploading: 5, waiting: '[OVERQUOTA] Mailbox is full' }], [200, DONE],
      ],
    })
    settings(IMAP)
    fireEvent.click(await screen.findByText('Import mail'))
    expect(screen.getByText(/uploaded to your mail server with the next sync/)).toBeTruthy()
    expect(await screen.findByText(/5 still to go. Waiting: \[OVERQUOTA\] Mailbox is full/)).toBeTruthy()
    expect(screen.getByText('Keep the export until this is through.')).toBeTruthy()
    expect(screen.queryByText(/All mail of/)).toBeNull()
    await act(async () => { await vi.advanceTimersByTimeAsync(5100) })
    expect(screen.queryByText(/still to go/)).toBeNull()
    expect(screen.getByText('All mail of tuta is on the mail server.')).toBeTruthy()
  })

  it('never says all is in when something is missing', async () => {
    const cases = [
      { ...DONE, refused: 3 },
      { ...DONE, whole: false, unsettled: 2 },
      { ...DONE, whole: false, imported: 0, duplicates: 7, gone: 7 },
      { ...DONE, whole: false, unreadable: 1, errors: ['a.eml: NOT READ, Permission denied'] },
      { ...DONE, whole: false, state: 'stopped', done: 2 },
      { ...DONE, whole: false, state: 'interrupted' },
      { ...DONE, whole: false, state: 'error', error: 'No space left on device' },
    ]
    const says = [
      /refused 3 imported/, /2 still being written/, /7 of those deleted here since/, /NOT READ, Permission denied/, /stopped after 2 of 7/,
      /It was interrupted/, /Import failed: No space left/,
    ]
    for (const [i, report] of cases.entries()) {
      await showing(report)
      expect(screen.getByText(says[i])).toBeTruthy()
      expect(screen.queryByText(/All mail of/)).toBeNull()
      expect(!!screen.queryByText(/Not all of tuta is in: keep it/)).toBe(!report.whole)
      cleanup()
    }
  })

  it('names the import it speaks of: another source may be picked', async () => {
    await showing({ ...DONE, queued: false, source: 'old-server', finished: 1_790_000_000 }, LOCAL)
    expect((screen.getByLabelText('Source') as HTMLSelectElement).value).toBe('tuta')
    expect(screen.getByText('old-server').parentElement!.textContent).toMatch(/^Last import: old-server, .*2026/)
    expect(screen.getByText('All mail of old-server is in this archive.')).toBeTruthy()
  })

  it('keeps asking after failed requests, the first one too', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const running = (done: number) => ({ state: 'running', source: 'tuta', total: 7, done })
    const calls = api({
      '/import/sources': [200, SOURCES],
      '/accounts/me-tuta/import': [
        [502, { detail: 'Bad gateway' }], [200, running(1)], [502, { detail: 'Bad gateway' }], [200, running(4)],
        [200, { ...DONE, queued: false }],
      ],
    })
    settings(LOCAL)
    await act(async () => { await vi.advanceTimersByTimeAsync(1100) })
    expect(screen.getByText('Importing tuta: 1 of 7')).toBeTruthy()
    expect(screen.getByRole('progressbar', { name: 'Import progress' })).toBeTruthy()
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    expect(screen.getByText('Importing tuta: 4 of 7')).toBeTruthy()
    await act(async () => { await vi.advanceTimersByTimeAsync(1000) })
    expect(screen.getByText('All mail of tuta is in this archive.')).toBeTruthy()
    const asked = () => calls.filter(c => c.path === '/accounts/me-tuta/import').length
    const before = asked()
    await act(async () => { await vi.advanceTimersByTimeAsync(8000) })
    expect(asked()).toBe(before)
  })

  it('shows the import that is running already when another cannot start', async () => {
    api({
      '/import/sources': [200, SOURCES],
      'GET /accounts/me-tuta/import': [
        [200, { state: 'idle' }], [200, { state: 'running', source: 'other', total: 9, done: 3 }],
      ],
      'POST /accounts/me-tuta/import': [409, { detail: 'An import into this account is already running' }],
    })
    settings(LOCAL)
    await screen.findByText('Gelen Kutusu → Inbox (5)')
    const button = screen.getByText('Import') as HTMLButtonElement
    fireEvent.click(button)
    expect(button.disabled).toBe(true) // no second one by a double click
    expect(await screen.findByText('Importing other: 3 of 9')).toBeTruthy()
    expect(screen.getByRole('alert').textContent).toContain('already running')
  })

  it('takes no answer from before the import began', async () => {
    let answer: (r: Response) => void = () => {}
    vi.stubGlobal('fetch', vi.fn((path: string, init?: RequestInit) => {
      if (path.endsWith('/import/sources')) return Promise.resolve(json(SOURCES))
      if (init?.method === 'POST') return Promise.resolve(json({ state: 'running', source: 'tuta', total: 7, done: 0 }))
      return new Promise<Response>(r => { answer = r })
    }))
    settings(LOCAL)
    await screen.findByText('Gelen Kutusu → Inbox (5)')
    fireEvent.click(screen.getByText('Import'))
    expect(await screen.findByText('Importing tuta: 0 of 7')).toBeTruthy()
    await act(async () => { answer(json({ state: 'idle' })) })
    expect(screen.getByText('Importing tuta: 0 of 7')).toBeTruthy()
  })

  it('shows where the mailbox was found and what will not be read', async () => {
    const [, tuta] = SOURCES.sources
    api({
      '/import/sources': [200, { ...SOURCES, sources: [{
        ...tuta, kind: 'maildir', inside: 'var/vmail/alice/Maildir', complete: false,
        notes: ['NOT READ, no permission or a disk error: alice/Maildir/.Private'],
      }, { name: 'closed', kind: null, messages: 0, folders: [], error: 'No .eml files; NOT READ: closed' }] }],
      '/accounts/me-tuta/import': [200, { state: 'idle' }],
    })
    settings(LOCAL)
    expect(await screen.findByText('var/vmail/alice/Maildir')).toBeTruthy()
    expect(screen.getByText(/alice\/Maildir\/.Private/).closest('.form-error')).toBeTruthy()
    expect(screen.getByText('closed: No .eml files; NOT READ: closed')).toBeTruthy()
  })

  it('shows what the mail server refused, and where it is kept when the account goes', async () => {
    api({
      '/import/sources': [200, SOURCES], '/accounts/work/import': [200, { state: 'idle' }],
      '/accounts/work?delete_mail=false': [
        [409, { detail: 'An import into this account did not stop; try again' }],
        [200, { ok: true, kept: '/data/unfiled/work-1' }],
      ],
    })
    settings({ ...IMAP, unfiled: 3 })
    expect(await screen.findByText(/refused 3 messages/)).toBeTruthy()
    expect(screen.getByText('accounts/work/outbox/failed')).toBeTruthy()
    const answers = [true, false, true, false]
    const told: string[] = []
    vi.stubGlobal('confirm', () => answers.shift())
    vi.stubGlobal('alert', (text: string) => { told.push(text) })
    fireEvent.click(screen.getByText('Remove account'))
    expect(await screen.findByText(/did not stop; try again/)).toBeTruthy()
    fireEvent.click(screen.getByText('Remove account'))
    await waitFor(() => expect(told).toEqual([expect.stringContaining('/data/unfiled/work-1')]))
  })

  it('says where to put an export when the import folder is empty', async () => {
    api({ '/import/sources': [200, { directory: '/srv/import', sources: [] }],
          '/accounts/me-tuta/import': [200, { state: 'idle' }] })
    settings(LOCAL)
    fireEvent.click(await screen.findByText('Import mail'))
    expect(await screen.findByText('Nothing in the import folder yet.')).toBeTruthy()
    expect(screen.getByText('/srv/import')).toBeTruthy()
    expect((screen.getByText('Import') as HTMLButtonElement).disabled).toBe(true)
  })
})

describe('Sidebar of a local archive', () => {
  it('offers importing mail where an IMAP account offers setting up sending', () => {
    const open = vi.fn()
    render(<Sidebar accounts={[LOCAL]} current={LOCAL} statuses={{}} data={null} activeQuery=""
                    canCompose={false} onCompose={() => {}} onSetUpSending={open}
                    onSwitchAccount={() => {}} onAddAccount={() => {}} onOpen={() => {}}
                    onLabelMenu={() => {}} />)
    expect(screen.queryByText('Set up sending')).toBeNull()
    fireEvent.click(screen.getByText('Import mail'))
    expect(open).toHaveBeenCalled()
  })
})

describe('Refreshing after a sync', () => {
  it('also when the sync was too quick to be seen running', async () => {
    const { renderHook } = await import('@testing-library/react')
    const { useSyncRefresh } = await import('./mailbox/useSyncRefresh')
    const refresh = vi.fn()
    const rows = { page: 0, checked: new Set<string>(), threads: [] } as never
    const idle = (last: number) => ({ state: 'idle', last_success: last }) as never
    const { rerender } = renderHook(({ status }) => useSyncRefresh(status, null, rows, 50, refresh),
                                    { initialProps: { status: idle(100) } })
    expect(refresh).not.toHaveBeenCalled()
    rerender({ status: idle(100) })
    expect(refresh).not.toHaveBeenCalled()
    rerender({ status: idle(105) }) // idle → idle, but it ran: a local archive after an import
    expect(refresh).toHaveBeenCalledTimes(1)
  })
})
