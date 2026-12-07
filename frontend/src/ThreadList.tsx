import { useEffect, useRef } from 'react'
import type { Thread } from './api'
import { formatListDate } from './util'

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

export function ThreadList({ threads, cursor, checked, snippets, hiddenLabels, onOpen, onCursor,
                             onCheck, onStar }: Props) {
  const listRef = useRef<HTMLUListElement>(null)

  useEffect(() => {
    const el = listRef.current?.children[cursor] as HTMLElement | undefined
    el?.scrollIntoView({ block: 'nearest' })
  }, [cursor])

  return (
    <ul className="thread-list" ref={listRef} role="list">
      {threads.map((t, i) => {
        const unread = t.tags.includes('unread')
        const starred = t.tags.includes('flagged')
        const isChecked = checked.has(t.thread_id)
        const labels = t.tags.filter(tag => !HIDDEN_TAGS.has(tag) && !hiddenLabels.has(tag))
        const snippet = snippets[t.thread_id]
        return (
          <li key={t.thread_id}
              className={`thread-row ${i === cursor ? 'selected' : ''} ${unread ? 'unread' : ''} ${isChecked ? 'checked' : ''}`}
              onClick={() => onOpen(i)}
              onMouseEnter={() => onCursor(i)}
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
              {labels.slice(0, 3).map(tag => <span key={tag} className="tag">{tag}</span>)}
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
