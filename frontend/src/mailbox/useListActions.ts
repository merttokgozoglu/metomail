import { useCallback } from 'react'
import * as api from '../api'
import type { Account, Action, Thread } from '../api'
import type { Toast } from './Toast'
import type { OpenThreadState } from './useOpenThread'
import type { ThreadRows } from './useThreadList'

/** API selection for list rows: threads in conversation view, messages otherwise. */
export function selectionOf(items: Thread[]): api.Selection {
  const messageIds = items.filter(t => t.message_id).map(t => t.message_id as string)
  const threadIds = items.filter(t => !t.message_id).map(t => t.thread_id)
  return { thread_ids: threadIds, message_ids: messageIds }
}

// What undoes an action, and how to announce it.
const UNDO: Partial<Record<Action, [Action, string | null]>> = {
  archive: ['inbox', 'archive'], trash: ['inbox', 'trash'], spam: ['not_spam', 'spam'],
  read: ['unread', null], unread: ['read', null], star: ['unstar', null], unstar: ['star', null],
}
const SOURCE_VIEWS = new Set(['inbox', 'archive', 'sent', 'drafts', 'spam', 'trash'])
const LEAVE_TO: Partial<Record<Action, string>> = { archive: 'archive', trash: 'trash', spam: 'spam' }

/** What undoes ``action`` taken in view ``source``: put the messages back in the
 *  folder they were taken from. That used to be the Inbox whatever the view, so
 *  undoing a trash in Archive or Sent filed the mail into the Inbox (product
 *  audit). Folder accounts use undoFromOrigins instead when the server reports
 *  where each message came from; this is the fallback, and Gmail's labels and
 *  searches keep the Inbox: where a message came from is not known there. */
export function undoFor(action: Action, source: string | null, folder: string | undefined,
                        account: { topology: string; roles: Record<string, string>; role_folders?: Record<string, string> }):
    { action: Action; folder?: string; source: string | null } | null {
  const now = action === 'move' ? (folder ? `folder:${folder}` : null) : (LEAVE_TO[action] ?? null)
  let from: string | null = null
  if (source?.startsWith('folder:')) from = source.slice('folder:'.length)
  else if (source && source !== 'inbox' && account.topology === 'folders') from = (account.role_folders ?? account.roles)[source] ?? null
  if (from && (LEAVE_TO[action] || action === 'move')) return { action: 'move', folder: from, source: now }
  if (action === 'move' && source === 'inbox') return { action: 'inbox', source: now }
  const undo = UNDO[action]
  return undo ? { action: undo[0], source: undo[1] } : null
}
/** Undo for a folder account from what the server reports: each message goes
 *  back to the folder it was taken from, searches included. One step per origin,
 *  in batches the API accepts. */
export function undoFromOrigins(action: Action, folder: string | undefined, origins: api.Origin[]):
    { action: Action; folder?: string; source: string; message_ids: string[] }[] | null {
  const now = action === 'move' ? (folder ? `folder:${folder}` : null) : (LEAVE_TO[action] ?? null)
  if (!now || !origins.length) return null
  const steps: { action: Action; folder?: string; source: string; message_ids: string[] }[] = []
  for (const o of origins) {
    for (let i = 0; i < o.message_ids.length; i += 1000) {
      const message_ids = o.message_ids.slice(i, i + 1000)
      steps.push(o.role === 'inbox' ? { action: 'inbox', source: now, message_ids }
                                    : { action: 'move', folder: o.folder, source: now, message_ids })
    }
  }
  return steps
}

const DONE: Partial<Record<Action, string>> = {
  archive: 'Archived', trash: 'Moved to Trash', spam: 'Marked as spam', inbox: 'Moved to Inbox',
  not_spam: 'Not spam', delete_forever: 'Deleted forever', move: 'Moved',
}

interface Options {
  account: Account
  view: string | null
  rows: ThreadRows
  thread: OpenThreadState
  refresh: () => void
  refreshSidebar: () => void
  notify: (t: Toast) => void
  fail: (e: unknown) => void
}

/** What the toolbar, the conversation view and the keyboard do to mail:
 *  archive, delete, spam, read, star, move and labels, applied to the open
 *  conversation, else the checked rows, else the cursor row; what the list
 *  shows next; and the toast that offers Undo. */
export function useListActions({ account, view, rows, thread, refresh, refreshSidebar, notify,
                                 fail }: Options) {
  const aid = account.id
  const { threads, rowsNow, checked, cursor, setList, setChecked, reload } = rows
  const { open, setOpen, openAt, wanted, detailOf, openThread, clearOpen } = thread

  const targets = useCallback((): Thread[] => {
    if (open) return [threads.find(t => t.thread_id === open.row.thread_id) ?? open.row]
    if (checked.size) return threads.filter(t => checked.has(t.thread_id))
    return threads[cursor] ? [threads[cursor]] : []
  }, [open, threads, checked, cursor])

  const perform = useCallback(async (action: Action, items: Thread[] = targets(), folder?: string) => {
    if (!items.length) return
    if (action === 'delete_forever' &&
        !confirm(`Delete ${items.length} conversation(s) forever? This cannot be undone.`)) return
    const sel = selectionOf(items)
    const source = view && (SOURCE_VIEWS.has(view) || view.startsWith('folder:')) ? view : null
    let outcome: api.ActOutcome
    try {
      outcome = await api.act(aid, action, sel, folder, source)
    } catch (e) { return fail(e) }
    const unnamed = outcome.unnamed ?? 0
    let left = ''
    if (outcome.skipped) {
      const many = outcome.skipped > 1
      left = action === 'delete_forever'
        ? `${outcome.skipped} message${many ? 's were' : ' was'} not deleted: the list showed other mail with ` +
          'the same ID. If it still does, that mail is in another folder.'
        : `${outcome.skipped} message${many ? 's are' : ' is'} in more than one folder ` +
          `and ${many ? 'were' : 'was'} left alone. Open the folder to act on one copy.`
    }
    if (unnamed) {
      left = [left, `${unnamed} message${unnamed > 1 ? 's were' : ' was'} left alone: the sender gave ` +
                    `${unnamed > 1 ? 'them' : 'it'} an ID that cannot be searched for.`].filter(Boolean).join(' ')
    }
    if (left) {
      notify({ text: left })
      if (!outcome.messages) {
        if (action === 'delete_forever') reload()
        return
      }
    }
    const leaves = ['archive', 'trash', 'spam', 'inbox', 'not_spam', 'delete_forever', 'move']
                     .includes(action)
    const gone = new Set(items.map(t => t.thread_id))
    // The answer can take seconds, while a sync is writing: the list may be
    // another one by now, and the user somewhere else.
    if (leaves) {
      const now = rowsNow.current
      setList(l => {
        const kept = l?.threads.filter(t => !gone.has(t.thread_id))
        return l && kept ? { ...l, threads: kept, total: Math.max(0, l.total - l.threads.length + kept.length) } : l
      })
      setChecked(prev => new Set([...prev].filter(id => !gone.has(id))))
      if (open && wanted.current === open.row.thread_id) {
        // Gmail behaviour: after acting on an open conversation, show the next one.
        const at = now.findIndex(t => t.thread_id === open.row.thread_id)
        const remaining = now.filter(t => !gone.has(t.thread_id))
        const next = at >= 0 ? at : openAt
        if (remaining[next]) openThread(next, remaining)
        else clearOpen()
      }
    } else if (open) {
      const row = open.row
      detailOf(row).then(d => setOpen(o => o && o.row.thread_id === row.thread_id ? { ...o, detail: d } : o))
        .catch(() => {})
    }
    // Refill the page from the server. Only taking the rows out left the page
    // short, and the next page then started past the conversations that had
    // moved up into this one: they were never shown.
    reload()
    refreshSidebar()
    const steps = account.topology === 'folders' && outcome.origins?.length
      ? undoFromOrigins(action, folder, outcome.origins) : null
    const undoIt = steps ? null : undoFor(action, source, folder, account)
    const undoAct = steps
      ? async () => {
          for (const s of steps) {
            await api.act(aid, s.action, { thread_ids: [], message_ids: s.message_ids }, s.folder, s.source)
          }
        }
      : undoIt && (() => api.act(aid, undoIt.action, sel, undoIt.folder, undoIt.source))
    if (DONE[action]) {
      notify({ text: [`${DONE[action]}: ${outcome.messages} message${outcome.messages === 1 ? '' : 's'}`, left]
                       .filter(Boolean).join('. '),
               undo: undoAct ? async () => { await undoAct(); refresh() } : undefined })
    }
  }, [aid, account, view, targets, open, openAt, wanted, rowsNow, openThread, detailOf, reload,
      refreshSidebar, notify, fail, refresh, setList, setChecked, setOpen, clearOpen])

  const toggleStar = (items: Thread[] = targets()) => {
    const starred = items.every(t => t.tags.includes('flagged'))
    perform(starred ? 'unstar' : 'star', items)
  }

  // What the label picker chose, for the rows it was opened for.
  const applyLabels = async (items: Thread[], add: string[], remove: string[]) => {
    try {
      await api.applyLabels(aid, selectionOf(items), add, remove)
      refresh()
      if (open) {
        const row = open.row
        detailOf(row).then(d => setOpen(o => o && o.row.thread_id === row.thread_id ? { ...o, detail: d } : o))
          .catch(() => {})
      }
    } catch (e) { fail(e) }
  }

  return { targets, perform, toggleStar, applyLabels }
}
