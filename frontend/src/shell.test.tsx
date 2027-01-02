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

describe('an answer that takes its time', () => {
  // While a sync writes, archiving or labelling can take seconds.
  async function slowly(name: 'act' | 'applyLabels' | 'listThreads') {
    let answer: (given: unknown) => void = () => {}
    mocked[name].mockImplementationOnce(() => new Promise(done => { answer = done }))
    return (given: unknown) => flush(async () => { answer(given) })
  }
  const shown = () => document.querySelector('.tv-subject h2')?.textContent
  const openRow = async (id: string) => {
    fireEvent.click(screen.getByText(`Subject ${id}`))
    await waitFor(() => expect(shown()).toBe(`Subject ${id}`))
    await flush(async () => {})
  }

  it('labels the conversation it was for, and leaves the next one on screen', async () => {
    await mailbox([row('aaaa'), row('bbbb')])
    await openRow('aaaa')
    const answer = await slowly('applyLabels')
    fireEvent.keyDown(window, { key: 'l' })
    fireEvent.change(await screen.findByPlaceholderText('Filter or create a label'), { target: { value: 'Work' } })
    fireEvent.click(screen.getByText('Apply'))
    await waitFor(() => expect(mocked.applyLabels).toHaveBeenCalled())
    fireEvent.keyDown(window, { key: 'j' })
    await waitFor(() => expect(shown()).toBe('Subject bbbb'))
    await answer({ ok: true })
    await flush(async () => {})
    expect(shown()).toBe('Subject bbbb')
  })

  it('opens nothing for one who has gone back to the list', async () => {
    await mailbox([row('aaaa'), row('bbbb')])
    await openRow('aaaa')
    const answer = await slowly('act')
    fireEvent.keyDown(window, { key: 'e' })
    fireEvent.click(screen.getByTitle('Back to list (u)'))
    await waitFor(() => expect(shown()).toBeUndefined())
    mocked.listThreads.mockResolvedValue(page([row('bbbb')]))
    mocked.getThread.mockClear()
    await answer({ ok: true, messages: 1, skipped: 0, origins: [] })
    await waitFor(() => expect(screen.queryByText('Subject aaaa')).toBeNull())
    expect(shown()).toBeUndefined()
    expect(mocked.getThread).not.toHaveBeenCalled()
  })

  it('does not replace the conversation that is being read by then', async () => {
    await mailbox([row('aaaa'), row('bbbb'), row('cccc')])
    await openRow('aaaa')
    const answer = await slowly('act')
    fireEvent.keyDown(window, { key: 'e' })
    for (const id of ['bbbb', 'cccc']) {
      fireEvent.keyDown(window, { key: 'j' })
      await waitFor(() => expect(shown()).toBe(`Subject ${id}`))
      await flush(async () => {})
    }
    mocked.listThreads.mockResolvedValue(page([row('bbbb'), row('cccc')]))
    await answer({ ok: true, messages: 1, skipped: 0, origins: [] })
    await flush(async () => {})
    expect(shown()).toBe('Subject cccc')
  })

  it('a page asked for from a conversation does not come over another view', async () => {
    mocked.listThreads.mockResolvedValue(page([row('aaaa')], 120))
    render(<App onSignedOut={() => {}} />)
    await screen.findByText('Subject aaaa')
    await openRow('aaaa')
    const answer = await slowly('listThreads')
    fireEvent.keyDown(window, { key: 'j' })
    mocked.listThreads.mockResolvedValue(page([row('sent')], 120))
    const box = screen.getByRole('searchbox', { name: 'Search mail' })
    fireEvent.change(box, { target: { value: 'in:sent' } })
    fireEvent.submit(box.closest('form')!)
    await screen.findByText('Subject sent')
    await answer(page([row('late')], 120))
    await flush(async () => {})
    expect(shown()).toBeUndefined()
    expect(screen.queryByText('Subject late')).toBeNull()
    expect(screen.getByText('Subject sent')).toBeTruthy()
  })

  it('the cursor is on the conversation just read, though the list has moved', async () => {
    await mailbox([row('aaaa'), row('bbbb')])
    let answer: (d: ThreadDetail) => void = () => {}
    mocked.getThread.mockImplementationOnce(() => new Promise(done => { answer = done }))
    fireEvent.click(screen.getByText('Subject bbbb'))
    mocked.listThreads.mockResolvedValue(page([row('new'), row('aaaa'), row('bbbb')]))
    fireEvent.click(screen.getByTitle('Refresh'))
    await screen.findByText('Subject new')
    await flush(async () => { answer(detail('bbbb')) })
    await waitFor(() => expect(shown()).toBe('Subject bbbb'))
    fireEvent.click(screen.getByTitle('Back to list (u)'))
    await screen.findByText('Subject new')
    fireEvent.keyDown(window, { key: 'e' })
    await waitFor(() => expect(lastAct()?.[2]).toEqual({ thread_ids: ['bbbb'], message_ids: [] }))
  })
})

describe('the pane that the list and a conversation share', () => {
  it('starts each conversation at its top, and has the list where it was left', async () => {
    await mailbox([row('aaaa'), row('bbbb')])
    const pane = document.querySelector('main.thread-list-container')!
    pane.scrollTop = 300
    fireEvent.click(screen.getByText('Subject bbbb'))
    await waitFor(() => expect(document.querySelector('.thread-detail')).toBeTruthy())
    await flush(async () => {})  // the keys are the conversation's now
    expect(pane.scrollTop).toBe(0)
    pane.scrollTop = 900
    fireEvent.keyDown(window, { key: 'k' })
    await waitFor(() => expect(document.querySelector('.tv-subject h2')?.textContent).toBe('Subject aaaa'))
    expect(pane.scrollTop).toBe(0)
    pane.scrollTop = 900
    fireEvent.click(screen.getByTitle('Back to list (u)'))
    await screen.findByText('Subject bbbb')
    expect(pane.scrollTop).toBe(300)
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
  it('names the document that the search found a message by', () => {
    const found = (names: string[], total: number) => ({ found_in: { names, total, messages: ['m@x'] } })
    render(<ThreadList threads={[row('t', found(['bill.pdf', 'plan.docx'], 2)), row('u', { found_in: null }),
                                 row('v', found(['a.pdf', 'b.pdf'], 14)), row('w', found(['c.pdf'], 1))]}
                       cursor={0} checked={new Set()} snippets={{}} hiddenLabels={new Set()} onOpen={() => {}}
                       onCursor={() => {}} onCheck={() => {}} onStar={() => {}} />)
    const named = screen.getAllByTitle(/^Found in/)
    expect(named.map(n => [n.title, n.querySelector('.name')?.textContent, n.lastChild?.textContent]))
      .toEqual([['Found in bill.pdf, plan.docx', 'bill.pdf', '+1'],
                ['Found in a.pdf, b.pdf and 12 more', 'a.pdf', '+13'], ['Found in c.pdf', 'c.pdf', 'c.pdf']])
  })

  it('says what a search can miss in attached documents, and looks again until it is all read', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      const answer = (more: object) => mocked.listThreads.mockResolvedValue({ ...page([row('aaaa')]), ...more })
      const note = () => screen.findByText(/^This search can miss/).then(n => n.textContent)
      answer({ unsearched: { left: 1200, total: 6000, stopped: '' } })
      render(<App onSignedOut={() => {}} />)
      const some = `${(1200).toLocaleString()} of ${(6000).toLocaleString()} messages with documents`
      expect(await note()).toContain(`${some} are still to be read, the newest first.`)
      answer({ unsearched: { left: 1200, total: 6000, stopped: 'less than 1 GB is free on the disk' } })
      await flush(() => vi.advanceTimersByTimeAsync(9000))
      expect(await note())
        .toContain(`reading them has stopped, with ${some} to go: less than 1 GB is free on the disk.`)
      const asked = mocked.listThreads.mock.calls.length
      await flush(() => vi.advanceTimersByTimeAsync(60_000))
      expect(mocked.listThreads.mock.calls.length).toBe(asked)  // that takes somebody to change it
    } finally {
      vi.useRealTimers()
    }
  })

  it('says when a search was not looked for in documents', async () => {
    mocked.listThreads.mockResolvedValue({ ...page([row('aaaa')]), too_common: true })
    render(<App onSignedOut={() => {}} />)
    expect(await screen.findByText(/^Attached documents were not searched/)).toBeTruthy()
  })

  it('shows at once what was found in the documents of mail that has just come', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      mocked.listThreads.mockResolvedValue({ ...page([]), looking: true })
      render(<App onSignedOut={() => {}} />)
      await flush(() => vi.advanceTimersByTimeAsync(100))
      mocked.listThreads.mockResolvedValue(page([row('aaaa')]))
      await flush(() => vi.advanceTimersByTimeAsync(2500))
      expect(screen.getByText('Subject aaaa')).toBeTruthy()
    } finally {
      vi.useRealTimers()
    }
  })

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
    await flush(async () => {})
    const calls = mocked.listThreads.mock.calls.length
    await flush(async () => { vi.advanceTimersByTime(3 * FILL_EVERY_MS) })
    expect(mocked.listThreads.mock.calls.length).toBe(calls)
  })
})

describe('answers that come out of turn', () => {
  interface Asked { q: string; p: number; answer: (rows: Thread[]) => Promise<void>; refuse: () => Promise<void> }
  const start = async () => {
    const asked: Asked[] = []
    mocked.listThreads.mockImplementation((_aid: string, q: string, p: number) => new Promise((resolve, reject) => {
      asked.push({ q, p, answer: rows => flush(async () => { resolve(page(rows, 200)) }),
                   refuse: () => flush(async () => { reject(new Error('No answer.')) }) })
    }))
    let tell: (s: Record<string, unknown>) => void = () => {}
    mocked.subscribeSync.mockImplementation((cb: typeof tell) => { tell = cb; return () => {} })
    render(<App onSignedOut={() => {}} />)
    await waitFor(() => expect(asked.length).toBe(1))
    await asked[0].answer([row('first')])
    let ended = 0
    const synced = () => flush(async () => { tell({ a: { state: 'idle', last_success: ++ended } }) })
    await synced()
    const places = () => asked.map(a => `${a.q} ${a.p}`)
    const shown = () => [...document.querySelectorAll('.thread-subject')].map(e => e.textContent)
    return { asked, synced, places, shown }
  }
  const pages = () => document.querySelector('.page-info')?.textContent

  it('a sync that ends while a page is being turned does not turn it back', async () => {
    const { asked, synced, places, shown } = await start()
    fireEvent.click(screen.getByTitle('Older'))
    await synced()
    expect(places()).toEqual(['tag:inbox 0', 'tag:inbox 1', 'tag:inbox 1'])
    await asked[2].answer([row('later')])
    await asked[1].answer([row('sooner')])
    expect(shown()).toEqual(['Subject later'])
    expect(pages()).toContain('51–')
  })

  it('a refresh of the list before does not replace what was searched for', async () => {
    const { asked, synced, places, shown } = await start()
    await synced()
    const box = screen.getByRole('searchbox')
    fireEvent.change(box, { target: { value: 'lunch' } })
    fireEvent.submit(box.closest('form')!)
    expect(places()).toEqual(['tag:inbox 0', 'tag:inbox 0', 'lunch 0'])
    await asked[2].answer([row('found')])
    await asked[1].answer([row('first'), row('new')])
    expect(shown()).toEqual(['Subject found'])
    await synced()
    expect(places()[3]).toBe('lunch 0')
  })

  it('a page that does not come leaves the one on screen, which goes on being refreshed', async () => {
    const { asked, synced, places, shown } = await start()
    fireEvent.click(screen.getByLabelText('Select Subject first'))
    fireEvent.click(screen.getByTitle('Older'))
    await asked[1].refuse()
    expect(await screen.findByText('No answer.')).toBeTruthy()
    expect(shown()).toEqual(['Subject first'])
    await synced()
    expect(places()[2]).toBe('tag:inbox 0')
    await asked[2].answer([row('new'), row('first')])
    expect(shown()).toEqual(['Subject new', 'Subject first'])
    expect((screen.getByLabelText('Select Subject first') as HTMLInputElement).checked).toBe(true)
  })

  it('the cursor goes with its row when a refresh puts others above it', async () => {
    const { asked, synced } = await start()
    const scrolled = Element.prototype.scrollIntoView as ReturnType<typeof vi.fn>
    await synced()
    await asked[1].answer([row('one'), row('two'), row('three')])
    fireEvent.keyDown(window, { key: 'j' })
    scrolled.mockClear()
    await synced()
    await asked[2].answer([row('one'), row('found now'), row('two'), row('three')])
    fireEvent.keyDown(window, { key: 'e' })
    await waitFor(() => expect(lastAct()?.[2]).toEqual({ thread_ids: ['two'], message_ids: [] }))
    expect(scrolled).not.toHaveBeenCalled()  // the user may have scrolled elsewhere meanwhile
  })

  it('a slow refresh is shown although the next one has been asked for', async () => {
    const { asked, synced, shown } = await start()
    await synced()
    await synced()
    await asked[1].answer([row('one')])
    expect(shown()).toEqual(['Subject one'])
    await asked[2].answer([row('two')])
    expect(shown()).toEqual(['Subject two'])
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
