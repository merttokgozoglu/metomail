// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import type { Account, SyncStatus, Thread, ThreadDetail } from './api'
import { LabelPicker } from './LabelPicker'
import { StatusDot } from './Sidebar'
import { SyncBanner } from './SyncProgress'
import { ThreadView } from './ThreadView'
import { LONG_PRESS_MS, ThreadList } from './ThreadList'

afterEach(cleanup)
beforeAll(() => {
  // jsdom has no layout, so no scrollIntoView.
  Element.prototype.scrollIntoView = vi.fn()
})

const thread = (id: string, tags: string[], subject = `Subject ${id}`): Thread => ({
  thread_id: id, subject, authors: 'Ada', date_relative: 'Today', timestamp: 0,
  matched: 1, total: 1, tags,
})

describe('ThreadList', () => {
  it('shows labels but not system tags, and marks unread rows', () => {
    render(<ThreadList threads={[thread('a', ['unread', 'inbox', 'Work', 'attachment'])]} cursor={0}
                       checked={new Set()} snippets={{ a: 'hello there' }} hiddenLabels={new Set()}
                       onOpen={() => {}} onCursor={() => {}} onCheck={() => {}} onStar={() => {}} />)
    expect(screen.getByText('Work')).toBeTruthy()
    expect(screen.queryByText('inbox')).toBeNull()
    expect(screen.getByText(/hello there/)).toBeTruthy()
    expect(document.querySelector('.thread-row.unread')).not.toBeNull()
  })

  it('selecting a row does not open it; clicking does', () => {
    const onOpen = vi.fn()
    const onCheck = vi.fn()
    render(<ThreadList threads={[thread('a', [])]} cursor={0} checked={new Set()} snippets={{}}
                       hiddenLabels={new Set()} onOpen={onOpen} onCursor={() => {}}
                       onCheck={onCheck} onStar={() => {}} />)
    fireEvent.click(screen.getByLabelText('Select Subject a'))
    expect(onCheck).toHaveBeenCalledWith('a', true)
    expect(onOpen).not.toHaveBeenCalled()
    fireEvent.click(screen.getByText('Subject a'))
    expect(onOpen).toHaveBeenCalledWith(0)
  })

  describe('on a phone', () => {
    const phone = (matches: boolean) => {
      window.matchMedia = ((q: string) => ({
        matches, media: q, addEventListener: () => {}, removeEventListener: () => {},
      })) as unknown as typeof window.matchMedia
    }
    afterEach(() => {
      vi.useRealTimers()
      delete (window as { matchMedia?: unknown }).matchMedia
    })
    const list = (checked: Set<string>, onOpen = vi.fn(), onCheck = vi.fn()) => {
      render(<ThreadList threads={[thread('a', []), thread('b', [])]} cursor={0} checked={checked}
                         snippets={{}} hiddenLabels={new Set()} onOpen={onOpen} onCursor={() => {}}
                         onCheck={onCheck} onStar={() => {}} />)
      return { onOpen, onCheck }
    }

    it('a long press selects the conversation without opening it', () => {
      phone(true)
      vi.useFakeTimers()
      const { onOpen, onCheck } = list(new Set())
      const row = screen.getByText('Subject a')
      fireEvent.pointerDown(row, { pointerType: 'touch', isPrimary: true, clientX: 5, clientY: 5 })
      vi.advanceTimersByTime(LONG_PRESS_MS)
      fireEvent.pointerUp(row, { pointerType: 'touch', isPrimary: true })
      fireEvent.click(row)
      expect(onCheck).toHaveBeenCalledWith('a', true)
      expect(onOpen).not.toHaveBeenCalled()
    })

    it('a finger that moves (a scroll) selects nothing', () => {
      phone(true)
      vi.useFakeTimers()
      const { onCheck } = list(new Set())
      const row = screen.getByText('Subject a')
      fireEvent.pointerDown(row, { pointerType: 'touch', isPrimary: true, clientX: 5, clientY: 5 })
      fireEvent.pointerMove(row, { pointerType: 'touch', isPrimary: true, clientX: 5, clientY: 40 })
      vi.advanceTimersByTime(LONG_PRESS_MS)
      expect(onCheck).not.toHaveBeenCalled()
    })

    it('while selecting, a tap selects or clears instead of opening', () => {
      phone(true)
      const { onOpen, onCheck } = list(new Set(['a']))
      expect(document.querySelector('.thread-list.selecting')).not.toBeNull()
      fireEvent.click(screen.getByText('Subject b'))
      fireEvent.click(screen.getByText('Subject a'))
      expect(onCheck.mock.calls).toEqual([['b', true], ['a', false]])
      expect(onOpen).not.toHaveBeenCalled()
    })

    it('a second finger (a pinch) cancels the pending press', () => {
      phone(true)
      vi.useFakeTimers()
      const { onCheck } = list(new Set())
      const a = screen.getByText('Subject a'), b = screen.getByText('Subject b')
      fireEvent.pointerDown(a, { pointerType: 'touch', isPrimary: true, pointerId: 1, clientX: 5, clientY: 5 })
      fireEvent.pointerDown(b, { pointerType: 'touch', isPrimary: false, pointerId: 2, clientX: 5, clientY: 60 })
      vi.advanceTimersByTime(LONG_PRESS_MS + 10)
      expect(onCheck).not.toHaveBeenCalled()
    })

    it('after a long press with no click (Android), the next click still acts', () => {
      phone(true)
      vi.useFakeTimers()
      const { onOpen, onCheck } = list(new Set())
      const a = screen.getByText('Subject a')
      fireEvent.pointerDown(a, { pointerType: 'touch', isPrimary: true, clientX: 5, clientY: 5 })
      vi.advanceTimersByTime(LONG_PRESS_MS)
      fireEvent.pointerCancel(a, { pointerType: 'touch', isPrimary: true })
      expect(onCheck).toHaveBeenCalledWith('a', true)
      vi.advanceTimersByTime(1000)
      fireEvent.click(screen.getByText('Subject b'))  // a screen reader: no pointer events
      expect(onOpen).toHaveBeenCalledWith(1)
    })

    it('on a wide screen a click still opens, and a mouse press selects nothing', () => {
      phone(false)
      vi.useFakeTimers()
      const { onOpen, onCheck } = list(new Set(['a']))
      const row = screen.getByText('Subject b')
      fireEvent.pointerDown(row, { pointerType: 'mouse', isPrimary: true, clientX: 5, clientY: 5 })
      vi.advanceTimersByTime(LONG_PRESS_MS)
      fireEvent.click(row)
      expect(onCheck).not.toHaveBeenCalled()
      expect(onOpen).toHaveBeenCalledWith(1)
    })
  })

  it('hides labels the user chose to hide', () => {
    render(<ThreadList threads={[thread('a', ['Newsletters'])]} cursor={0} checked={new Set()}
                       snippets={{}} hiddenLabels={new Set(['Newsletters'])} onOpen={() => {}}
                       onCursor={() => {}} onCheck={() => {}} onStar={() => {}} />)
    expect(screen.queryByText('Newsletters')).toBeNull()
  })
})

describe('LabelPicker', () => {
  it('applies only what changed, and can create a new label', () => {
    const onApply = vi.fn()
    render(<LabelPicker x={0} y={0} labels={['Work', 'Travel']} applied={new Set(['Work'])}
                        onApply={onApply} onClose={() => {}} />)
    fireEvent.click(screen.getByLabelText('Work'))      // remove
    fireEvent.change(screen.getByPlaceholderText(/Filter or create/), { target: { value: 'Taxes' } })
    fireEvent.click(screen.getByText('Apply'))
    expect(onApply).toHaveBeenCalledWith(['Taxes'], ['Work'])
  })

  it('closes without a request when nothing changed', () => {
    const onApply = vi.fn()
    const onClose = vi.fn()
    render(<LabelPicker x={0} y={0} labels={['Work']} applied={new Set(['Work'])}
                        onApply={onApply} onClose={onClose} />)
    fireEvent.click(screen.getByText('Apply'))
    expect(onApply).not.toHaveBeenCalled()
    expect(onClose).toHaveBeenCalled()
  })
})

describe('Keyboard reach', () => {
  it('the cursor row can take focus, and focusing a row moves the cursor', () => {
    const onCursor = vi.fn()
    render(<ThreadList threads={[thread('a', []), thread('b', [])]} cursor={0} checked={new Set()}
                       snippets={{}} hiddenLabels={new Set()} onOpen={() => {}} onCursor={onCursor}
                       onCheck={() => {}} onStar={() => {}} />)
    const rows = document.querySelectorAll('.thread-row')
    expect(rows[0].getAttribute('tabindex')).toBe('0')
    expect(rows[1].getAttribute('tabindex')).toBe('-1')
    fireEvent.focus(rows[1])
    expect(onCursor).toHaveBeenCalledWith(1)
  })
})

const status = (over: Partial<SyncStatus>): SyncStatus => ({
  state: 'idle', phase: '', folder: '', pulled: 0, remote_total: 0, elapsed_seconds: 0,
  last_success: 1, error: '', error_kind: '', rate_limited: false, pending: 0, step: 0, steps: 0, percent: null,
  percent_of: '', eta_seconds: null, done: 0, total: 0, downloading: 0, resumes_in: 0, ...over,
})

describe('StatusDot', () => {
  it('warns after a partial sync, which used to show nothing', () => {
    const error = 'Some messages could not be synced; will retry. (Junk: message too large)'
    render(<StatusDot status={status({ error, error_kind: 'partial' })} />)
    expect(screen.getByRole('img', { name: error }).className).toContain('warning')
  })
  it('names a folder that does not sync, and since when', () => {
    const since = new Date(2026, 6, 27, 14, 5).getTime() / 1000
    const error = 'Some messages could not be synced; will retry.'
    render(<StatusDot status={status({ error, error_kind: 'partial', behind: [{ folder: 'Spam', since }] })} />)
    const dot = screen.getByRole('img', { name: /^Spam has not synced since .*27.*2026/ })
    expect(dot.title).toContain(error)
  })
  it('shows failures as errors and a clean idle as nothing', () => {
    render(<StatusDot status={status({ state: 'error', error: 'Cannot resolve server', error_kind: 'server' })} />)
    expect(screen.getByRole('img', { name: /Sync failed: Cannot resolve server/ }).className).toContain('error')
    cleanup()
    const { container } = render(<StatusDot status={status({})} />)
    expect(container.innerHTML).toBe('')
  })
})

describe('SyncBanner', () => {
  const account = { id: 'a', email: 'me@x.test' } as unknown as Account
  const says = (over: Partial<SyncStatus>) => {
    cleanup()
    const { container } = render(<SyncBanner status={status({ state: 'syncing', elapsed_seconds: 58, ...over })}
                                             account={account} hasMail onFix={() => {}} />)
    return [...container.querySelectorAll('.sync-status-text > span')].map(e => e.textContent)
  }
  const allMail = { phase: 'mbsync', folder: '[Gmail]/All Mail', step: 2, steps: 4, total: 451285 }

  it('says which step, how far and how long, where it said only "Syncing" and "58s"', () => {
    expect(says({ ...allMail, percent: 62, percent_of: 'sync', eta_seconds: 64 })).toEqual(
      ['Step 2 of 4 · Checking All Mail for changes (451,285 messages)', '62% · about 1 min left'])
    const bar = screen.getByRole('progressbar', { name: 'Sync' })
    expect(bar.getAttribute('aria-valuenow')).toBe('62')
    expect((bar.firstChild as HTMLElement).style.width).toBe('62%')
  })
  it('admits it when nobody can know yet', () => {
    expect(says(allMail)[1]).toBe('58s so far · no estimate yet')
    expect(screen.getByRole('progressbar').hasAttribute('aria-valuenow')).toBe(false)
  })
  it('counts a first download by message, and says that the percentage is of this folder', () => {
    expect(says({ ...allMail, folder: 'INBOX', downloading: 180000, done: 18000, total: 180000, percent: 10,
                  percent_of: 'folder', eta_seconds: 9000, pulled: 17950 })).toEqual(
      ['Step 2 of 4 · Downloading Inbox: 18,000 of 180,000', '17,950 new · 10% of this folder · about 3 h left for it'])
  })
  it('names new mail, queued changes, uploads and a wait the server asked for', () => {
    expect(says({ ...allMail, downloading: 1, percent: 97, percent_of: 'sync', eta_seconds: 4 })).toEqual(
      ['Step 2 of 4 · Downloading new mail from All Mail', '97% · a few seconds left'])
    // The first sync after an update knows no percentage, but it is no first download.
    expect(says({ ...allMail, downloading: 5, done: 451280 })[0]).toBe('Step 2 of 4 · Downloading new mail from All Mail')
    expect(says({ phase: 'pending', step: 1, steps: 3, done: 3, total: 12 })[0]).toBe('Step 1 of 3 · Sending your changes: 3 of 12')
    expect(says({ phase: 'uploading', step: 5, steps: 5, done: 100, total: 3400 })[0])
      .toBe('Step 5 of 5 · Uploading imported messages: 100 of 3,400')
    expect(says({ ...allMail, phase: 'rate-limited', resumes_in: 45 })).toEqual(
      ['Step 2 of 4 · The mail server asked us to slow down. Going on in 45s', ''])
  })
  it('says so when it takes longer than it should', () => {
    expect(says({ ...allMail, percent_of: 'sync' })[1]).toBe('58s so far · longer than expected')
  })
  it('tells a screen reader the step, and not every second of it', () => {
    says({ ...allMail, percent: 62, percent_of: 'sync', eta_seconds: 64 })
    expect(screen.getByRole('status').textContent).toBe('Sync, step 2 of 4: Checking for new mail')
    says({ phase: 'pending', step: 1, steps: 3, done: 3, total: 12 })
    expect(screen.getByRole('status').textContent).toBe('Sync, step 1 of 3: Sending your changes')
    says({ phase: 'uploading', step: 4, steps: 4, done: 100, total: 3400 })
    expect(screen.getByRole('status').textContent).toBe('Sync, step 4 of 4: Uploading imported messages')
  })
  it('keeps saying which folders do not sync, which "will retry" hid for five months', () => {
    const since = new Date(2026, 6, 27, 14, 5).getTime() / 1000
    const show = (over: Partial<SyncStatus>) => {
      cleanup()
      render(<SyncBanner status={status({ error: 'why', error_kind: 'partial', ...over })}
                         account={account} hasMail onFix={() => {}} />)
      return screen.getByText(/New mail there does not show here/)
    }
    const spam = { folder: '[Gmail]/Spam', since }
    for (const over of [{}, { state: 'syncing', elapsed_seconds: 2 }, { state: 'syncing', elapsed_seconds: 60 }] as const) {
      expect(show({ ...over, behind: [spam] }).textContent).toMatch(/^Spam has not synced since .*27.*2026/)
    }
    expect(screen.getByRole('progressbar')).toBeTruthy() // beside it, in a long sync
    expect(show({ behind: [spam, { folder: 'INBOX', since: 0 }] }).textContent).toContain('Inbox has never synced.')
    const five = ['A', 'B', 'C', 'D', 'E'].map(folder => ({ folder, since }))
    expect(show({ behind: five }).textContent).toContain('2 more folders do not sync.')
    expect(show({ behind: five.slice(1) }).textContent).toContain('1 more folder does not sync.')
    expect(show({ behind: [{ ...spam, anew: false }] }).textContent).toMatch(/2026[^:]*:?[^:]*\. New mail there/)
    expect(show({ behind: [{ ...spam, anew: true }] }).textContent)
      .toContain(': it was made again on the server, and the messages here are from before. New mail there')
  })
  it('survives a server from before it, which says nothing of steps', () => {
    const { step, steps, percent, percent_of, eta_seconds, done, total, downloading, resumes_in, ...old } =
      status({ state: 'syncing', phase: 'mbsync', folder: 'INBOX', elapsed_seconds: 30 })
    void [step, steps, percent, percent_of, eta_seconds, done, total, downloading, resumes_in]
    const { container } = render(<SyncBanner status={old as SyncStatus} account={account} hasMail onFix={() => {}} />)
    expect(container.textContent).toContain('Checking Inbox for changes')
  })
  it('says nothing of steps for a local archive, which has none', () => {
    expect(says({ phase: 'waiting' })).toEqual(['Waiting for an import to let go of the archive…', ''])
  })
})

describe('LabelPicker note', () => {
  it('says labels stay local on servers without labels, and not on Gmail', () => {
    render(<LabelPicker x={0} y={0} labels={['Work']} applied={new Set()} localOnly
                        onApply={() => {}} onClose={() => {}} />)
    expect(screen.getByText(/Labels stay in metomail/)).toBeTruthy()
    cleanup()
    render(<LabelPicker x={0} y={0} labels={['Work']} applied={new Set()}
                        onApply={() => {}} onClose={() => {}} />)
    expect(screen.queryByText(/Labels stay in metomail/)).toBeNull()
  })
})

describe('ThreadView of a conversation found by an attached document', () => {
  const message = (id: string) => ({
    id, sender: { name: id, email: `${id}@x.test` }, to_list: [], cc_list: [], reply_to_list: [],
    from: id, to: '', cc: '', reply_to: '', date: '', timestamp: 0,
    subject: 'Plan', tags: [], body_html: '', body_text: `Text of ${id}`, has_attachment: false,
  })
  const opened = (foundIn?: string[]) => {
    const scroll = Element.prototype.scrollIntoView as ReturnType<typeof vi.fn>
    scroll.mockClear()
    render(
      <ThreadView account={{ id: 'a', topology: 'folders', roles: {} } as unknown as Account}
                  thread={{ thread_id: 't', subject: 'Plan', tags: [], messages: ['one', 'two', 'three'].map(message) }}
                  foundIn={foundIn} allowed={null} translation={null} position={1} total={1} folders={[]}
                  hiddenLabels={new Set()} onBack={() => {}} onPrev={() => {}} onNext={() => {}}
                  onAction={() => {}} onStar={() => {}} onLabels={() => {}} onAllowedChanged={() => {}} />)
    const open = [...document.querySelectorAll('.msg-expanded .msg-from')].map(e => e.textContent)
    const to = scroll.mock.contexts.map(e => (e as Element).querySelector('.msg-from')?.textContent)
    cleanup()
    return { open, to }
  }
  it('opens the message that has it, and goes there', () => {
    expect(opened()).toEqual({ open: ['three'], to: [] })
    expect(opened(['two'])).toEqual({ open: ['two', 'three'], to: ['two'] })
    expect(opened(['one'])).toEqual({ open: ['one', 'three'], to: [] })  // it is at the top already
  })
  it('stays there while the messages above grow, until the reader scrolls', () => {
    let grow = () => {}
    const ended = vi.fn()
    vi.stubGlobal('ResizeObserver', class {
      constructor(then: () => void) { grow = then }
      observe() { grow() }
      disconnect() { ended() }
    })
    try {
      expect(opened(['two']).to).toEqual(['two', 'two'])
      expect(ended).toHaveBeenCalled()
    } finally { vi.unstubAllGlobals() }
  })
})

describe('ThreadView Move to Inbox', () => {
  const sent: ThreadDetail = {
    thread_id: 't', subject: 'Plan', tags: ['sent'],
    messages: [{
      id: 'm@x', sender: { name: 'Me', email: 'me@x.test' }, to_list: [], cc_list: [], reply_to_list: [],
      from: 'Me <me@x.test>', to: 'bob@x.test', cc: '', reply_to: '', date: '', timestamp: 0,
      subject: 'Plan', tags: ['sent'], body_html: '', body_text: 'Plan', has_attachment: false,
    }],
  }
  const view = (canMoveToInbox?: boolean) => render(
    <ThreadView account={{ id: 'a', topology: 'folders', roles: {} } as unknown as Account} thread={sent}
                allowed={null} translation={null} position={1} total={1} folders={[]} hiddenLabels={new Set()}
                canMoveToInbox={canMoveToInbox} onBack={() => {}} onPrev={() => {}} onNext={() => {}}
                onAction={() => {}} onStar={() => {}} onLabels={() => {}} onAllowedChanged={() => {}} />)
  it('is offered for mail outside the Inbox, but not from Sent or Drafts', () => {
    view()
    expect(screen.queryByTitle('Move to Inbox')).not.toBeNull()
    cleanup()
    view(false)
    expect(screen.queryByTitle('Move to Inbox')).toBeNull()
  })
})
