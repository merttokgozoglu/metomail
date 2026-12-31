import type { Account, SyncStatus } from './api'
import { formatDuration } from './util'

interface Props {
  status?: SyncStatus
  account: Account
  hasMail: boolean
  onFix: () => void
}

/** A thin banner under the header while an account syncs, or when its sync fails. */
export function SyncBanner({ status, account, hasMail, onFix }: Props) {
  if (!status) return null
  if (status.state === 'error') {
    return (
      <div className="error-banner" role="alert">
        <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 18 }}>error_outline</span>
        <span>
          {account.email}: {status.error || 'sync failed'}
        </span>
        {status.error_kind === 'auth' && (
          <button className="banner-btn" onClick={onFix}>
            {account.auth === 'oauth' ? 'Sign in again' : 'Update password'}
          </button>
        )}
      </div>
    )
  }
  if (status.state !== 'syncing') return null
  // Routine background syncs of an established mailbox stay out of the way.
  if (hasMail && status.pulled < 20 && status.elapsed_seconds < 10) return null

  let text = 'Syncing…'
  if (status.phase === 'rate-limited') text = 'The server asked us to slow down — waiting before continuing'
  else if (status.phase === 'indexing') text = 'Indexing new mail…'
  else if (status.phase === 'waiting') text = 'Waiting for an import to let go of the archive…'
  else if (status.phase === 'labels') text = 'Importing labels…'
  else if (status.phase === 'pending') text = 'Sending your changes to the server…'
  else if (status.folder) text = `Syncing ${status.folder}`

  const parts: string[] = []
  if (status.pulled) parts.push(`${status.pulled.toLocaleString()} new`)
  if (status.remote_total) parts.push(`${status.remote_total.toLocaleString()} on server`)
  if (status.elapsed_seconds > 2) parts.push(formatDuration(status.elapsed_seconds))
  const progress = status.remote_total ? Math.min(100, (status.pulled / status.remote_total) * 100) : 0

  return (
    <div className="sync-progress" role="status">
      <div className={`sync-bar ${status.rate_limited ? 'rate-limited' : 'active'}`}>
        <div className="sync-bar-fill" style={progress ? { width: `${progress}%` } : undefined} />
      </div>
      <div className="sync-status-text">
        <span>{text}</span>
        <span className="sync-percent">{parts.join(' · ')}</span>
      </div>
    </div>
  )
}
