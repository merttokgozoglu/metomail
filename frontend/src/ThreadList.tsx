import { useEffect, useRef, type PointerEvent } from 'react'
import type { Thread } from './api'
import { useNarrow } from './useNarrow'
import { formatListDate } from './util'

/** How long a finger rests on a row before it is selected. */
export const LONG_PRESS_MS = 450
const MOVE_SLOP_PX = 10
/** How soon after lifting the finger the click that ends a long press comes. */
const CLICK_AFTER_PRESS_MS = 400

interface Press { timer: number, x: number, y: number, fired: boolean }

const HIDDEN_TAGS = new Set(['unread', 'signed', 'passed', 'replied', 'encrypted', 'new', 'inbox',
                             'flagged', 'attachment', 'sent', 'draft', 'archive'])

interface Props {
  threads: Thread[]
  cursor: number
  checked: Set<string>
  snippets: Record<string, string>
  hiddenLabels: Set<string>
  onOpen: (index: number) => void
  onCursor: (index: number) => void
  onCheck: (threadId: string, checked: boolean) => void
  onStar: (thread: Thread) => void
}

/** The attached document that a search found the conversation by. */
function FoundIn({ names, total }: { names: string[]; total: number }) {
  const unnamed = total - names.length
  return (
    <span className="thread-document"
          title={`Found in ${names.join(', ')}${unnamed > 0 ? ` and ${unnamed.toLocaleString()} more` : ''}`}>
      <span aria-hidden="true" className="material-icons-outlined">description</span>
      <span className="sr-only">Found in </span>
      <bdi className="name">{names[0]}</bdi>
      {total > 1 && <span>+{(total - 1).toLocaleString()}</span>}
    </span>
  )
}

export function ThreadList({ threads, cursor, checked, snippets, hiddenLabels, onOpen, onCursor,
                             onCheck, onStar }: Props) {
  const listRef = useRef<HTMLUListElement>(null)
  // Phones hide the checkboxes: a long press selects a conversation, and while
  // any is selected a tap selects or clears one instead of opening it. There
  // was no way to act on several conversations on a phone.
  const narrow = useNarrow()
  const selecting = narrow && checked.size > 0
  const press = useRef<Press | null>(null)
  // Until when a click is the one that ends a long press (iOS sends it,
  // Android does not), which must not also open or toggle the row.
  const swallowClickUntil = useRef(0)

  function cancelPress() {
    if (press.current) window.clearTimeout(press.current.timer)
    press.current = null
  }

  function startPress(e: PointerEvent, id: string) {
    // Any new finger ends a pending press: a second one is a pinch or a scroll.
    cancelPress()
    if (!narrow || e.pointerType === 'mouse' || !e.isPrimary) return
    if ((e.target as HTMLElement).closest('button, input')) return
    const p: Press = { timer: 0, x: e.clientX, y: e.clientY, fired: false }
    p.timer = window.setTimeout(() => {
      p.fired = true
      onCheck(id, true)
      navigator.vibrate?.(10)
    }, LONG_PRESS_MS)
    press.current = p
  }

  function movePress(e: PointerEvent) {
    const p = press.current
    if (p && !p.fired && Math.hypot(e.clientX - p.x, e.clientY - p.y) > MOVE_SLOP_PX) cancelPress()
  }

  function endPress(e: PointerEvent, lifted: boolean) {
    if (lifted && press.current?.fired) swallowClickUntil.current = e.timeStamp + CLICK_AFTER_PRESS_MS
    cancelPress()
  }

  useEffect(() => cancelPress, [])

  // The cursor row is kept in view when the keyboard moves it, not when the
  // mouse does: hovering a row half under the toolbar or the window's edge
  // scrolled the list under the pointer. Nor when a refresh moves the row, and
  // the cursor with it.
  const byPointer = useRef(false)
  const cursorRow = threads[cursor]?.thread_id
  const last = useRef<{ cursor: number; row: string | undefined } | null>(null)
  useEffect(() => {
    const was = last.current
    last.current = { cursor, row: cursorRow }
    if (byPointer.current) {
      byPointer.current = false
      return
    }
    if (was && (was.cursor === cursor || was.row === cursorRow)) return
    const el = listRef.current?.children[cursor] as HTMLElement | undefined
    el?.scrollIntoView({ block: 'nearest' })
  }, [cursor, cursorRow])

  function pointTo(i: number) {
    if (i === cursor) return
    byPointer.current = true
    onCursor(i)
  }

  return (
    <ul className={`thread-list ${selecting ? 'selecting' : ''}`} ref={listRef} role="list">
      {threads.map((t, i) => {
        const unread = t.tags.includes('unread')
        const starred = t.tags.includes('flagged')
        const isChecked = checked.has(t.thread_id)
        const labels = t.tags.filter(tag => !HIDDEN_TAGS.has(tag) && !hiddenLabels.has(tag))
        const snippet = snippets[t.thread_id]
        return (
          <li key={t.thread_id}
              className={`thread-row ${i === cursor ? 'selected' : ''} ${unread ? 'unread' : ''} ${isChecked ? 'checked' : ''}`}
              onClick={e => {
                if (e.timeStamp < swallowClickUntil.current) {
                  swallowClickUntil.current = 0
                  return
                }
                if (selecting) onCheck(t.thread_id, !isChecked)
                else onOpen(i)
              }}
              onPointerDown={e => startPress(e, t.thread_id)}
              onPointerMove={movePress}
              onPointerUp={e => endPress(e, true)}
              onPointerCancel={e => endPress(e, false)}
              onContextMenu={e => { if (press.current) e.preventDefault() }}
              onMouseEnter={() => pointTo(i)}
              // Reachable by keyboard: Tab lands on the cursor row, j/k or the
              // arrows move it, Enter opens it (the shortcut handler).
              tabIndex={i === cursor ? 0 : -1}
              onFocus={() => onCursor(i)}
              aria-current={i === cursor ? 'true' : undefined}>
            <input type="checkbox" className="thread-check" checked={isChecked}
                   aria-label={`Select ${t.subject}`}
                   onClick={e => e.stopPropagation()}
                   onChange={e => onCheck(t.thread_id, e.target.checked)} />
            <button className={`thread-star ${starred ? 'starred' : ''}`}
                    onClick={e => { e.stopPropagation(); onStar(t) }}
                    title={starred ? 'Unstar' : 'Star'} aria-label={starred ? 'Unstar' : 'Star'}>
              <span aria-hidden="true" className="material-icons-outlined">{starred ? 'star' : 'star_border'}</span>
            </button>
            <span className="thread-authors">{t.authors}</span>
            <div className="thread-content">
              {labels.slice(0, 3).map(tag => <span key={tag} className="tag" title={tag}>{tag}</span>)}
              {labels.length > 3 && (
                <span className="tag more" title={labels.slice(3).join(', ')}>+{labels.length - 3}</span>
              )}
              {t.found_in && <FoundIn {...t.found_in} />}
              <span className="thread-subject">{t.subject}</span>
              {snippet && <span className="thread-snippet"> — {snippet}</span>}
            </div>
            {t.total > 1 && <span className="thread-count">{t.total}</span>}
            {t.tags.includes('attachment') && (
              <span aria-hidden="true" className="material-icons-outlined thread-attach" title="Has attachments">attach_file</span>
            )}
            <span className="thread-date">{formatListDate(t.timestamp) || t.date_relative}</span>
          </li>
        )
      })}
    </ul>
  )
}
