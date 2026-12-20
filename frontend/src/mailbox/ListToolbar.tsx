import type { MouseEvent } from 'react'
import type { Action, Thread, ThreadPage } from '../api'

interface Props {
  threads: Thread[]
  checked: Set<string>
  onChecked: (checked: Set<string>) => void
  list: ThreadPage | null
  page: number
  pageSize: number
  query: string
  view: string | null
  onAction: (action: Action) => void
  onLabels: (e: MouseEvent) => void
  onRefresh: () => void
  onPage: (page: number) => void
}

/** Above the list: select all and refresh, what can be done to the checked
 *  rows, and the pages. */
export function ListToolbar({ threads, checked, onChecked, list, page, pageSize, query, view, onAction, onLabels,
                              onRefresh, onPage }: Props) {
  const total = list?.total ?? 0
  const from = page * pageSize + 1
  const to = Math.min((page + 1) * pageSize, total)
  const allChecked = threads.length > 0 && threads.every(t => checked.has(t.thread_id))
  const inTrash = query === 'tag:deleted'
  const inSpam = query === 'tag:spam'
  const selectedThreads = threads.filter(t => checked.has(t.thread_id))
  const selectedInInbox = selectedThreads.some(t => t.tags.includes('inbox'))
  const selectedOutside = selectedThreads.some(t => !t.tags.includes('inbox'))
  return (
    <div className={`thread-list-toolbar ${checked.size ? 'selecting' : ''}`}>
      <div className="toolbar-actions">
        {checked.size > 0 && (
          // Phones only (styles.css): their rows have no checkboxes to clear.
          <button className="btn-icon clear-selection" title="Clear selection"
                  aria-label="Clear selection" onClick={() => onChecked(new Set())}>
            <span aria-hidden="true" className="material-icons-outlined">close</span>
          </button>
        )}
        <input type="checkbox" className="select-all" checked={allChecked}
               aria-label="Select all"
               onChange={() => onChecked(allChecked ? new Set()
                                                    : new Set(threads.map(t => t.thread_id)))} />
        {checked.size === 0 ? (
          <button className="btn-icon" title="Refresh" onClick={onRefresh}>
            <span aria-hidden="true" className="material-icons-outlined">refresh</span>
          </button>
        ) : (
          <>
            {/* As in the conversation view: Archive for what is in the Inbox, Move
                to Inbox for the rest. Archive used to be the only choice, and in
                Archive or a search it did nothing to mail outside the Inbox. Not in
                Sent or Drafts: it would move your own mail out of them. */}
            {!inTrash && !inSpam && selectedInInbox &&
              <ToolButton icon="archive" title="Archive (e)" onClick={() => onAction('archive')} />}
            {!inTrash && !inSpam && selectedOutside && view !== 'sent' && view !== 'drafts' &&
              <ToolButton icon="move_to_inbox" title="Move to Inbox" onClick={() => onAction('inbox')} />}
            {inTrash && <ToolButton icon="restore_from_trash" title="Restore to Inbox" onClick={() => onAction('inbox')} />}
            {inSpam && <ToolButton icon="report_off" title="Not spam" onClick={() => onAction('not_spam')} />}
            {!inSpam && <ToolButton icon="report" title="Report spam (!)" onClick={() => onAction('spam')} />}
            {inTrash
              ? <ToolButton icon="delete_forever" title="Delete forever" onClick={() => onAction('delete_forever')} />
              : <ToolButton icon="delete" title="Delete (#)" onClick={() => onAction('trash')} />}
            <ToolButton icon="drafts" title="Mark as read" onClick={() => onAction('read')} />
            <ToolButton icon="mark_email_unread" title="Mark as unread" onClick={() => onAction('unread')} />
            <ToolButton icon="label" title="Labels (l)" onClick={onLabels} />
            <span className="selection-count">{checked.size} selected</span>
          </>
        )}
      </div>
      <div className="toolbar-spacer" />
      {total > 0 && (
        <div className="toolbar-pagination">
          <span className="page-info">
            {from.toLocaleString()}–{to.toLocaleString()} of {list?.total_is_exact ? '' : 'about '}
            {total.toLocaleString()}{list?.truncated ? '+' : ''}
          </span>
          <button className="btn-icon" disabled={page === 0} onClick={() => onPage(page - 1)} title="Newer">
            <span aria-hidden="true" className="material-icons-outlined">chevron_left</span>
          </button>
          <button className="btn-icon" disabled={to >= total} onClick={() => onPage(page + 1)} title="Older">
            <span aria-hidden="true" className="material-icons-outlined">chevron_right</span>
          </button>
        </div>
      )}
    </div>
  )
}

function ToolButton({ icon, title, onClick }: {
  icon: string; title: string; onClick: (e: MouseEvent) => void
}) {
  return (
    <button className="btn-icon" title={title} aria-label={title} onClick={onClick}>
      <span aria-hidden="true" className="material-icons-outlined">{icon}</span>
    </button>
  )
}
