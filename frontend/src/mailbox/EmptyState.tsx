import { DEFAULT_QUERY } from './useViewHistory'

export function EmptyState({ query, syncing }: { query: string; syncing: boolean }) {
  const inbox = query === DEFAULT_QUERY
  return (
    <div className="empty-state">
      <span aria-hidden="true" className="material-icons-outlined icon">{syncing ? 'cloud_sync' : inbox ? 'inbox' : 'search_off'}</span>
      <div>{syncing ? 'Your mail is on its way. Messages appear here as they arrive.'
                    : inbox ? 'Inbox zero. Nicely done.' : 'Nothing matches.'}</div>
    </div>
  )
}
