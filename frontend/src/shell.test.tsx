// @vitest-environment jsdom
// The app shell and the mailbox list, driven as a user would, against a mocked API.
import { act as flush, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import * as api from './api'
import type { Account, Thread, ThreadDetail, ThreadPage } from './api'
import App, { FILL_EVERY_MS } from './App'
import { ThreadList } from './ThreadList'
import { takesText } from './util'

vi.mock('./api', async orig => {
  const real = await orig<typeof import('./api')>()
  return {
    ...real,
    listAccounts: vi.fn(), serverConfig: vi.fn(), getPreferences: vi.fn(), allowedImages: vi.fn(),
    syncAccount: vi.fn().mockResolvedValue({ ok: true }), subscribeSync: vi.fn(() => () => {}), googleReturn: vi.fn(() => null), sidebar: vi.fn(),
    listThreads: vi.fn(), snippets: vi.fn(), getThread: vi.fn(), getMessage: vi.fn(), act: vi.fn(),
    applyLabels: vi.fn(), attachments: vi.fn(), logout: vi.fn(),
  }
})
const mocked = api as unknown as Record<string, ReturnType<typeof vi.fn>>

const row = (id: string, extra: Partial<Thread> = {}): Thread => ({
  thread_id: id, subject: `Subject ${id}`, authors: 'Ada', date_relative: '', timestamp: 0,
  matched: 1, total: 1, tags: ['inbox'], ...extra,
})
const page = (rows: Thread[], total = rows.length): ThreadPage =>
  ({ threads: rows, total, total_is_exact: true, page: 0, page_size: 50, ignored: [] })
const detail = (id: string): ThreadDetail => ({ thread_id: id, subject: `Subject ${id}`, tags: ['inbox'], messages: [] })
const account = {
  id: 'a', email: 'me@x.test', name: 'Me', imap: {}, smtp: null, provider: 'generic', topology: 'folders',
  roles: { inbox: 'INBOX', archive: 'Archive' }, separator: '/', gmail_labels: false, signature: '',
  sync_enabled: true, save_sent: true, auth: 'password', created: 0, status: undefined,
} as unknown as Account

afterEach(() => { cleanup(); vi.clearAllMocks(); localStorage.clear(); history.replaceState(null, '', '/') })
beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn()  // jsdom has no layout
  window.matchMedia = ((q: string) => ({ matches: false, media: q, addEventListener: () => {},
                                          removeEventListener: () => {} })) as unknown as typeof window.matchMedia
})
beforeEach(() => {
  mocked.listAccounts.mockResolvedValue([account])
  mocked.serverConfig.mockResolvedValue({ version: 't', auth_enabled: false, translation: { enabled: false, host: null },
                                          sync_interval: 60 })
  mocked.getPreferences.mockResolvedValue({ conversation_view: true, theme: 'auto', page_size: 50,
                                            translation_enabled: false, translation_target: 'en', auto_translate: [] })
  mocked.allowedImages.mockResolvedValue(null)
  mocked.sidebar.mockResolvedValue({ views: [], folders: [], labels: [] })
  mocked.snippets.mockResolvedValue({})
  mocked.getThread.mockImplementation((_a: string, id: string) => Promise.resolve(detail(id)))
  mocked.act.mockResolvedValue({ ok: true, messages: 1, skipped: 0, origins: [] })
  mocked.applyLabels.mockResolvedValue({ ok: true })
  mocked.attachments.mockResolvedValue([])
})

async function mailbox(rows: Thread[]) {
  mocked.listThreads.mockResolvedValue(page(rows))
  render(<App onSignedOut={() => {}} />)
  await screen.findByText(`Subject ${rows[0].thread_id}`)
}
const lastAct = () => mocked.act.mock.calls[mocked.act.mock.calls.length - 1]

describe('the open conversation', () => {
  it('is what e archives, also after new mail moved the list under it', async () => {
    await mailbox([row('aaaa'), row('bbbb'), row('cccc')])
    fireEvent.click(screen.getByText('Subject bbbb'))
    await waitFor(() => expect(mocked.getThread).toHaveBeenCalledWith('a', 'bbbb'))
    // New mail arrives; starring refreshes the list, which now starts with it.
    mocked.listThreads.mockResolvedValue(page([row('new0'), row('aaaa'), row('bbbb'), row('cccc')]))
    fireEvent.keyDown(window, { key: 's' })
    await waitFor(() => expect(mocked.listThreads.mock.calls.length).toBeGreaterThan(1))
    await flush(async () => {})
    fireEvent.keyDown(window, { key: 'e' })
    await waitFor(() => expect(lastAct()[1]).toBe('archive'))
    expect(lastAct()[2]).toEqual({ thread_ids: ['bbbb'], message_ids: [] })
  })
})

describe('the list after an action', () => {
  it('refills the page, so the next page does not skip what moved up', async () => {
    const rows = Array.from({ length: 50 }, (_, i) => row(`r${String(i).padStart(3, '0')}`))
    await mailbox(rows)
    const calls = mocked.listThreads.mock.calls.length
    fireEvent.click(screen.getByLabelText('Select Subject r000'))
    fireEvent.click(screen.getByTitle('Archive (e)'))
    await waitFor(() => expect(mocked.listThreads.mock.calls.length).toBe(calls + 1))
    expect(mocked.listThreads.mock.calls[calls].slice(1, 3)).toEqual(['tag:inbox', 0])
  })

  it('says what was not deleted for good, and loads what the list shows now', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    mocked.sidebar.mockResolvedValue({ folders: [], labels: [], views: [
      { key: 'trash', label: 'Trash', icon: 'trash', query: 'tag:deleted', count: 0, more: false }] })
    await mailbox([row('aaaa', { tags: ['deleted'] })])
    fireEvent.click(await screen.findByText('Trash'))
    mocked.act.mockResolvedValue({ ok: true, messages: 0, skipped: 1, origins: [] })
    mocked.listThreads.mockResolvedValue(page([row('aaaa', { subject: 'The other scan', tags: ['deleted'] })]))
    fireEvent.click(screen.getAllByRole('checkbox')[1])
    fireEvent.click(screen.getByTitle('Delete forever'))
    await screen.findByText(/1 message was not deleted: the list showed other mail with the same ID/)
    expect(lastAct()[1]).toBe('delete_forever')
    await screen.findByText('The other scan')
    mocked.act.mockResolvedValue({ ok: true, messages: 2, skipped: 1, origins: [] })
    fireEvent.click(screen.getAllByRole('checkbox')[1])
    fireEvent.click(screen.getByTitle('Delete forever'))
    await screen.findByText(/^Deleted forever: 2 messages. 1 message was not deleted: /)
  })

  it('says why a message with an odd ID was left alone', async () => {
    await mailbox([row('aaaa')])
    mocked.act.mockResolvedValue({ ok: true, messages: 0, skipped: 0, unnamed: 1, origins: [] })
    fireEvent.click(screen.getAllByRole('checkbox')[1])
    fireEvent.click(screen.getByTitle('Archive (e)'))
    await screen.findByText('1 message was left alone: the sender gave it an ID that cannot be searched for.')
    screen.getByText('Subject aaaa')
    mocked.act.mockResolvedValue({ ok: true, messages: 3, skipped: 1, unnamed: 2, origins: [] })
    fireEvent.click(screen.getByTitle('Archive (e)'))
    await screen.findByText(new RegExp('^Archived: 3 messages. 1 message is in more than one folder .* ' +
                                       '2 messages were left alone: the sender gave them an ID'))
  })

  it('a page emptied by an action shows the last page that has mail', async () => {
    await mailbox([row('aaaa')])
    mocked.listThreads.mockImplementation((_a, _q, p: number) =>
      Promise.resolve(p === 1 ? page([], 50) : page([row('zzzz')], 50)))
    fireEvent.keyDown(window, { key: 'e' })
    await screen.findByText('Subject zzzz')
    expect(mocked.listThreads.mock.calls.map(c => c[2])).toContain(0)
  })
})

describe('keyboard shortcuts', () => {
  it('work after ticking a checkbox, and not while typing', async () => {
    await mailbox([row('aaaa'), row('bbbb')])
    const box = screen.getByLabelText('Select Subject bbbb')
    fireEvent.click(box)
    fireEvent.keyDown(box, { key: 'e' })
    await waitFor(() => expect(lastAct()?.[1]).toBe('archive'))
    expect(lastAct()[2]).toEqual({ thread_ids: ['bbbb'], message_ids: [] })
    mocked.act.mockClear()
    fireEvent.keyDown(screen.getByLabelText('Search mail'), { key: 'e' })
    await flush(async () => {})
    expect(mocked.act).not.toHaveBeenCalled()
  })

  it('takesText: text fields type, checkboxes and buttons do not', () => {
    const input = (type: string) => Object.assign(document.createElement('input'), { type })
    expect(takesText(input('text'))).toBe(true)
    expect(takesText(input('search'))).toBe(true)
    expect(takesText(document.createElement('textarea'))).toBe(true)
    expect(takesText(input('checkbox'))).toBe(false)
    expect(takesText(input('radio'))).toBe(false)
    expect(takesText(document.createElement('button'))).toBe(false)
    expect(takesText(null)).toBe(false)
  })
})

describe('labels in the message view', () => {
  it('name messages, not threads (a message id is not a thread id)', async () => {
    mocked.getPreferences.mockResolvedValue({ conversation_view: false, theme: 'auto', page_size: 50,
                                              translation_enabled: false, translation_target: 'en', auto_translate: [] })
    await mailbox([row('m1@x.test', { message_id: 'm1@x.test' })])
    fireEvent.click(screen.getByLabelText('Select Subject m1@x.test'))
    fireEvent.click(screen.getByTitle('Labels (l)'))
    fireEvent.change(screen.getByPlaceholderText('Filter or create a label'), { target: { value: 'Work' } })
    fireEvent.click(screen.getByText('Apply'))
    await waitFor(() => expect(mocked.applyLabels).toHaveBeenCalled())
    expect(mocked.applyLabels.mock.calls[0][1]).toEqual({ thread_ids: [], message_ids: ['m1@x.test'] })
  })
})

describe('ThreadList labels', () => {
  it('shows three, and says how many more there are', () => {
    render(<ThreadList threads={[row('aaaa', { tags: ['inbox', 'a', 'b', 'c', 'd', 'e'] })]} cursor={0}
                       checked={new Set()} snippets={{}} hiddenLabels={new Set()} onOpen={() => {}}
                       onCursor={() => {}} onCheck={() => {}} onStar={() => {}} />)
    expect(screen.getByText('c').getAttribute('title')).toBe('c')
    expect(screen.queryByText('d')).toBeNull()
    expect(screen.getByText('+2').getAttribute('title')).toBe('d, e')
  })
})

describe('ThreadList cursor', () => {
  it('follows the keyboard into view, but hovering does not scroll the list', () => {
    const rows = [row('aaaa'), row('bbbb'), row('cccc')]
    const onCursor = vi.fn()
    const props = { threads: rows, checked: new Set<string>(), snippets: {}, hiddenLabels: new Set<string>(),
                    onOpen: () => {}, onCursor, onCheck: () => {}, onStar: () => {} }
    const { rerender } = render(<ThreadList cursor={0} {...props} />)
    const scroll = Element.prototype.scrollIntoView as ReturnType<typeof vi.fn>
    scroll.mockClear()
    fireEvent.mouseEnter(screen.getByText('Subject cccc').closest('li')!)
    expect(onCursor).toHaveBeenCalledWith(2)
    rerender(<ThreadList cursor={2} {...props} />)
    expect(scroll).not.toHaveBeenCalled()
    rerender(<ThreadList cursor={1} {...props} />)  // j/k
    expect(scroll).toHaveBeenCalledTimes(1)
  })
})

describe('browser Back', () => {
  const views = [
    { key: 'inbox', label: 'Inbox', icon: 'inbox', query: 'tag:inbox', count: 0, more: false },
    { key: 'starred', label: 'Starred', icon: 'star', query: 'tag:flagged', count: 0, more: false },
  ]
  const lastQuery = () => mocked.listThreads.mock.calls[mocked.listThreads.mock.calls.length - 1][1]

  it('returns from a view to the one before, instead of leaving the app', async () => {
    mocked.sidebar.mockResolvedValue({ views, folders: [], labels: [] })
    await mailbox([row('aaaa')])
    fireEvent.click(await screen.findByText('Starred'))
    await waitFor(() => expect(lastQuery()).toBe('tag:flagged'))
    fireEvent.change(screen.getByLabelText('Search mail'), { target: { value: 'from:bob' } })
    fireEvent.submit(screen.getByRole('search'))
    await waitFor(() => expect(lastQuery()).toBe('from:bob'))
    history.back()
    await waitFor(() => expect(lastQuery()).toBe('tag:flagged'))
    expect((screen.getByLabelText('Search mail') as HTMLInputElement).value).toBe('')
    history.back()
    await waitFor(() => expect(lastQuery()).toBe('tag:inbox'))
  })

  it('with the drawer open closes the drawer and stays on the conversation', async () => {
    await mailbox([row('aaaa')])
    fireEvent.click(screen.getByText('Subject aaaa'))
    await screen.findByText('Subject aaaa', { selector: 'h2' })
    const menu = screen.getByLabelText('Mailboxes', { selector: 'button' })
    fireEvent.click(menu)
    expect(menu.getAttribute('aria-expanded')).toBe('true')
    history.back()
    await waitFor(() => expect(menu.getAttribute('aria-expanded')).toBe('false'))
    expect(screen.getByText('Subject aaaa', { selector: 'h2' })).toBeTruthy()
  })
})

describe('during a sync', () => {
  const syncing = { state: 'syncing', phase: 'mbsync', folder: 'INBOX', pulled: 10, remote_total: 900,
                    elapsed_seconds: 30, last_success: 0, error: '', error_kind: '', rate_limited: false, pending: 0,
                    step: 2, steps: 3, percent: null, percent_of: '', eta_seconds: null, done: 0, total: 900,
                    downloading: 0, resumes_in: 0 }
  afterEach(() => vi.useRealTimers())

  it('the list fills as mail is indexed, not only when the sync ends', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    mocked.subscribeSync.mockImplementation((cb: (s: Record<string, unknown>) => void) => {
      setTimeout(() => cb({ a: syncing }), 0)
      return () => {}
    })
    mocked.listThreads.mockResolvedValue(page([]))
    render(<App onSignedOut={() => {}} />)
    await screen.findByText(/Messages appear here as they arrive/)
    mocked.listThreads.mockResolvedValue(page([row('aaaa')]))
    await flush(async () => { vi.advanceTimersByTime(FILL_EVERY_MS + 100) })
    await screen.findByText('Subject aaaa')
  })

  it('the Sync button says how far it is and cannot queue the same work again', async () => {
    let tell: (s: Record<string, unknown>) => void = () => {}
    mocked.subscribeSync.mockImplementation((cb: typeof tell) => { tell = cb; return () => {} })
    mocked.listThreads.mockResolvedValue(page([row('aaaa')]))
    render(<App onSignedOut={() => {}} />)
    await screen.findByText('Subject aaaa')
    const button = () => screen.getByRole('button', { name: /^Sync/ }) as HTMLButtonElement
    mocked.syncAccount.mockResolvedValue({ ok: true })
    button().focus()
    fireEvent.click(button())
    expect(mocked.syncAccount).toHaveBeenCalledTimes(1)
    flush(() => tell({ a: { ...syncing, percent: 62, percent_of: 'sync' } }))
    expect(button().textContent).toContain('Syncing 62%')
    fireEvent.click(button())
    expect(mocked.syncAccount).toHaveBeenCalledTimes(1)
    expect(button().getAttribute('aria-disabled')).toBe('true')
    expect(document.activeElement).toBe(button())  // a disabled one would lose it
    flush(() => tell({ a: { ...syncing, percent: 10, percent_of: 'step' } }))
    expect(button().textContent).toContain('Syncing…')
    flush(() => tell({ a: { ...syncing, state: 'idle' } }))
    expect(button().getAttribute('aria-disabled')).toBe('false')
  })

  it('a full first page is left alone until the sync ends', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    mocked.subscribeSync.mockImplementation((cb: (s: Record<string, unknown>) => void) => {
      setTimeout(() => cb({ a: syncing }), 0)
      return () => {}
    })
    await mailbox(Array.from({ length: 50 }, (_, i) => row(`r${String(i).padStart(3, '0')}`)))
    const calls = mocked.listThreads.mock.calls.length
    await flush(async () => { vi.advanceTimersByTime(3 * FILL_EVERY_MS) })
    expect(mocked.listThreads.mock.calls.length).toBe(calls)
  })
})

describe('before the first account', () => {
  it('Settings and Sign out are within reach', async () => {
    mocked.listAccounts.mockResolvedValue([])
    mocked.serverConfig.mockResolvedValue({ version: 't', auth_enabled: true,
                                            translation: { enabled: false, host: null }, sync_interval: 60 })
    mocked.logout.mockResolvedValue(undefined)
    const onSignedOut = vi.fn()
    render(<App onSignedOut={onSignedOut} />)
    await screen.findByText('Add your first account')
    expect(screen.getByLabelText('Settings')).toBeTruthy()
    fireEvent.click(await screen.findByText('Sign out'))
    await waitFor(() => expect(onSignedOut).toHaveBeenCalled())
  })
})
