// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import type { Thread } from './api'
import { LabelPicker } from './LabelPicker'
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
