import type { Account, SyncStatus } from './api'
import { formatDuration, formatMessageDate, timeLeft } from './util'

interface Props {
  status?: SyncStatus
  account: Account
  hasMail: boolean
  onFix: () => void
}

// Before the server says more; also what one older than this page leaves out.
const UNTOLD = { step: 0, steps: 0, percent: null, percent_of: '', eta_seconds: null, done: 0, total: 0,
                 downloading: 0, resumes_in: 0 } as const

const folderName = (folder: string) =>
  folder === 'INBOX' ? 'Inbox' : folder.replace(/^\[(Gmail|Google Mail)\]\//, '')

/** Which folders do not sync, and since when; '' when all do. */
export function notSyncing(s?: SyncStatus): string {
  const behind = s?.behind ?? []
  const said = behind.slice(0, 3).map(b => (b.since
    ? `${folderName(b.folder)} has not synced since ${formatMessageDate('', b.since).full}`
    : `${folderName(b.folder)} has never synced`)
    + (b.anew ? ': it was made again on the server, and the messages here are from before.' : '.'))
  const more = behind.length - said.length
  if (more) said.push(more === 1 ? '1 more folder does not sync.' : `${more} more folders do not sync.`)
  return said.join(' ')
}

/** What the sync is doing right now, in words. */
function activity(s: SyncStatus): string {
  const folder = folderName(s.folder)
  const counted = `${s.done.toLocaleString()} of ${s.total.toLocaleString()}`
  switch (s.phase) {
    case 'pending': return s.total ? `Sending your changes: ${counted}` : 'Sending your changes'
    case 'uploading': return s.total ? `Uploading imported messages: ${counted}` : 'Uploading imported messages'
    case 'rate-limited': return `The mail server asked us to slow down. Going on in ${formatDuration(s.resumes_in)}`
    case 'waiting': return 'Waiting for an import to let go of the archive…'
    case 'indexing': return 'Making new mail searchable'
    case 'labels': return 'Reading Gmail labels'
  }
  if (!folder) return s.phase === 'mbsync' ? 'Connecting to the mail server' : 'Syncing…'
  if (s.downloading && s.percent_of === 'folder') return `Downloading ${folder}: ${counted}`
  if (s.downloading) return `Downloading new mail from ${folder}`
  const size = s.total ? ` (${s.total.toLocaleString()} message${s.total === 1 ? '' : 's'})` : ''
  return `Checking ${folder} for changes${size}`
}

/** The same for a screen reader: only what changes a few times a sync. */
function announcement(s: SyncStatus): string {
  const what = s.phase === 'rate-limited' ? 'The mail server asked us to slow down'
    : s.phase === 'mbsync' ? 'Checking for new mail' : activity({ ...s, total: 0 })
  return s.step ? `Sync, step ${s.step} of ${s.steps}: ${what}` : what
}

/** How far it is and how long it will take, or that nobody can know. */
function outlook(s: SyncStatus): string {
  const parts: string[] = []
  if (s.pulled) parts.push(`${s.pulled.toLocaleString()} new`)
  if (s.phase === 'rate-limited' || s.phase === 'waiting') return parts.join(' · ')
  const only = s.percent_of === 'folder' ? 'folder' : s.percent_of === 'step' ? 'step' : ''
  if (s.percent !== null) parts.push(`${s.percent}%${only && ` of this ${only}`}`)
  if (s.eta_seconds !== null) parts.push(timeLeft(s.eta_seconds) + (only && ' for it'))
  else {
    parts.push(`${formatDuration(s.elapsed_seconds)} so far`)
    if (s.percent_of === 'sync') parts.push('longer than expected')
    else if (s.percent === null && s.phase !== 'uploading') parts.push('no estimate yet')
  }
  return parts.join(' · ')
}

/** A thin banner under the header while an account syncs, or when its sync fails. */
export function SyncBanner({ status: told, account, hasMail, onFix }: Props) {
  if (!told) return null
  const status: SyncStatus = { ...UNTOLD, ...told }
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
  // Also during a sync, which would otherwise hide it every few minutes.
  const behind = notSyncing(status)
  const warning = behind && (
    <div className="warning-banner" role="status" title={status.error || undefined}>
      <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 18 }}>sync_problem</span>
      <span>{behind} New mail there does not show here.</span>
    </div>
  )
  // Routine background syncs of an established mailbox stay out of the way.
  const routine = hasMail && status.pulled < 20 && status.elapsed_seconds < 10
  if (status.state !== 'syncing' || routine) return warning || null

  return (
    <>
      {warning}
      <div className="sync-progress">
        <div className={`sync-bar ${status.phase === 'rate-limited' ? 'rate-limited' : 'active'}`} role="progressbar"
             aria-label="Sync" aria-valuemin={0} aria-valuemax={100} aria-valuenow={status.percent ?? undefined}>
          <div className="sync-bar-fill" style={status.percent === null ? undefined : { width: `${status.percent}%` }} />
        </div>
        <div className="sync-status-text">
          <span>{status.step > 0 && `Step ${status.step} of ${status.steps} · `}{activity(status)}</span>
          <span className="sync-percent">{outlook(status)}</span>
        </div>
        <div className="sr-only" role="status">{announcement(status)}</div>
      </div>
    </>
  )
}
