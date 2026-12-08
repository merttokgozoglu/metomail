// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import type { Account, SyncStatus, Thread, ThreadDetail } from './api'
import { LabelPicker } from './LabelPicker'
import { StatusDot } from './Sidebar'
import { ThreadView } from './ThreadView'
import { ThreadList } from './ThreadList'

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

describe('StatusDot', () => {
  const status = (over: Partial<SyncStatus>): SyncStatus => ({
    state: 'idle', phase: '', folder: '', pulled: 0, remote_total: 0, elapsed_seconds: 0,
    last_success: 1, error: '', error_kind: '', rate_limited: false, pending: 0, ...over,
  })
  it('warns after a partial sync, which used to show nothing', () => {
    const error = 'Some messages could not be synced; will retry. (Junk: message too large)'
    render(<StatusDot status={status({ error, error_kind: 'partial' })} />)
    expect(screen.getByRole('img', { name: error }).className).toContain('warning')
  })
  it('shows failures as errors and a clean idle as nothing', () => {
    render(<StatusDot status={status({ state: 'error', error: 'Cannot resolve server', error_kind: 'server' })} />)
    expect(screen.getByRole('img', { name: /Sync failed: Cannot resolve server/ }).className).toContain('error')
    cleanup()
    const { container } = render(<StatusDot status={status({})} />)
    expect(container.innerHTML).toBe('')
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
