import { useCallback, useEffect, useRef, useState } from 'react'
import { AddressInput, addressOf, splitRecipients } from './AddressInput'
import * as api from './api'
import type { Account } from './api'
import { formatSize } from './util'

export interface ComposeData {
  /** draft: continuing a draft saved in the account's Drafts folder. */
  mode: 'compose' | 'reply' | 'reply-all' | 'forward' | 'draft'
  to?: string
  cc?: string
  bcc?: string
  subject?: string
  body?: string
  in_reply_to?: string
  references?: string
  forwardFrom?: string // message id whose attachments are forwarded
  original?: string // the message replied to or forwarded: its draft is its own
  draftId?: string // the server draft being continued: moved to Trash once this is sent
  draftSource?: string // the view it is moved from ("drafts", or "folder:<name>")
  seq?: number // which opening of the dialog: a new one starts from scratch
}

interface Props {
  account: Account
  data: ComposeData
  onClose: () => void
  onSent: (refused: string[]) => void
}

const TITLES = { compose: 'New message', reply: 'Reply', 'reply-all': 'Reply all', forward: 'Forward', draft: 'Draft' }
const ADDRESS = /^[^@\s<>",;:]+@[^@\s<>",;:]+\.[^@\s<>",;:]+$/
const MAX_ATTACHMENTS = 25 * 1024 * 1024 // the server's limit (smtp.MAX_ATTACHMENTS)

interface Draft { to: string; cc: string; bcc: string; subject: string; body: string; files?: string[] }

function loadDraft(key: string): Draft | null {
  try {
    const saved = JSON.parse(localStorage.getItem(key) || 'null')
    return saved && typeof saved === 'object' ? saved : null
  } catch {
    return null
  }
}

export function ComposeDialog({ account, data, onClose, onSent }: Props) {
  // One draft per new message, and one per reply or forward of a message, so
  // closing a half-written reply (Escape, ×) keeps it like a new message.
  // Keyed on the message itself: the subject made two forwards of different
  // messages with one subject resume each other (compose audit). A server
  // draft's local copy is keyed on that draft: two replies saved to the same
  // message are two drafts.
  const draftKey = data.mode === 'compose'
    ? `metomail-draft-${account.id}`
    : data.mode === 'draft'
      ? `metomail-draft-${account.id}-draft-${data.draftId ?? ''}`
      : `metomail-draft-${account.id}-${data.mode}-${data.in_reply_to ?? data.original ?? data.forwardFrom ?? data.subject ?? ''}`
  // A signature typed with its own "-- " line got the separator twice. A
  // saved draft is continued as it was written, without one put above it.
  const own = (account.signature ?? '').replace(/^[ \t]*--[ \t]*(\r?\n|$)/, '')
  const signature = own.trim() && data.mode !== 'draft' ? `\n\n-- \n${own}` : ''
  // Resume a local draft, so a closed dialog or tab does not lose it.
  const [draft] = useState(() => loadDraft(draftKey))
  const [initial] = useState(() => ({
    to: data.to ?? '', cc: data.cc ?? '', bcc: data.bcc ?? '', subject: data.subject ?? '',
    body: signature + (data.body ?? ''),
  }))
  const [to, setTo] = useState(draft?.to ?? data.to ?? '')
  const [cc, setCc] = useState(draft?.cc ?? data.cc ?? '')
  const [bcc, setBcc] = useState(draft?.bcc ?? data.bcc ?? '')
  const [subject, setSubject] = useState(draft?.subject ?? data.subject ?? '')
  const [body, setBody] = useState(draft?.body ?? (signature + (data.body ?? '')))
  const [showCc, setShowCc] = useState(!!(draft?.cc || data.cc))
  const [showBcc, setShowBcc] = useState(!!(draft?.bcc || data.bcc))
  const [files, setFiles] = useState<File[]>([])
  // Files cannot be kept with a closed draft: the ones it had are named, so
  // it does not go out without them (the text came back, the files did not).
  const [reattach, setReattach] = useState<string[]>(() =>
    Array.isArray(draft?.files) ? draft.files.filter(n => typeof n === 'string') : [])
  // A forward's own files, which it fetches again when it is opened.
  const forwarded = useRef(new WeakSet<File>())
  const [sending, setSending] = useState(false)
  // Forward: the original's files are still downloading (Send waits for them).
  const [fetching, setFetching] = useState(!!data.forwardFrom)
  const [missing, setMissing] = useState('') // what could not be attached; stays shown
  const [error, setError] = useState('')
  const [minimized, setMinimized] = useState(false)
  // Sent or discarded: nothing to keep when the dialog goes away.
  const finished = useRef(false)
  const fileRef = useRef<HTMLInputElement>(null)
  const firstField = useRef<HTMLInputElement>(null)
  const bodyRef = useRef<HTMLTextAreaElement>(null)

  const saveDraft = useCallback(() => {
    const names = [...reattach, ...files.filter(f => !forwarded.current.has(f)).map(f => f.name)]
    const changed = to !== initial.to || cc !== initial.cc || bcc !== initial.bcc ||
      subject !== initial.subject || body.trim() !== initial.body.trim() || names.length > 0
    try {
      if (changed) localStorage.setItem(draftKey, JSON.stringify({ to, cc, bcc, subject, body, files: names }))
      else localStorage.removeItem(draftKey)
    } catch { /* storage full or disabled: the draft lives as long as the dialog */ }
  }, [draftKey, initial, to, cc, bcc, subject, body, files, reattach])

  useEffect(() => {
    const t = setTimeout(saveDraft, 1500)
    return () => clearTimeout(t)
  }, [saveDraft])

  // Replaced by another reply or forward while open: keep what was typed
  // since the last autosave.
  const latestSave = useRef(saveDraft)
  useEffect(() => { latestSave.current = saveDraft }, [saveDraft])
  useEffect(() => () => { if (!finished.current) latestSave.current() }, [])

  useEffect(() => {
    if (data.mode === 'compose' || data.mode === 'forward' || (data.mode === 'draft' && !data.to)) {
      firstField.current?.focus()
    } else {
      bodyRef.current?.focus()
      bodyRef.current?.setSelectionRange(0, 0)
    }
  }, [data.mode, data.to])

  useEffect(() => {
    if (!data.forwardFrom) return
    const id = data.forwardFrom
    let live = true
    // Send waits for these, and any that fail are named: a forward used to
    // go out without them, silently (compose audit).
    api.attachments(account.id, id).then(async list => {
      const out: File[] = []
      const failed: string[] = []
      // Images shown inside the message too: what is written here is plain text, and a
      // forwarded screenshot arrived as "[cid:image001.png@01DB]" alone.
      for (const a of list.filter(x => !x.nested)) {
        try {
          const res = await fetch(api.attachmentUrl(account.id, id, a.index))
          if (!res.ok) throw new Error(String(res.status))
          out.push(new File([await res.blob()], a.filename, { type: a.content_type }))
        } catch {
          failed.push(a.filename)
        }
      }
      if (!live) return
      out.forEach(f => forwarded.current.add(f))
      setFiles(f => [...f, ...out])
      if (failed.length) setMissing(`Not attached (could not be fetched): ${failed.join(', ')}`)
    }).catch(() => {
      if (live) setMissing('The original\'s attachments could not be fetched; none are attached')
    }).finally(() => { if (live) setFetching(false) })
    return () => { live = false }
  }, [account.id, data.forwardFrom])

  const send = async () => {
    // Ctrl+Enter reaches here while a send is in flight; it sent twice.
    if (sending || fetching) return
    const toList = splitRecipients(to)
    const ccList = splitRecipients(cc)
    const bccList = splitRecipients(bcc)
    if (!toList.length) return setError('Add at least one recipient.')
    // Each entry must be one address: the first bracketed address of a
    // longer one passed here and the server refused the whole field.
    const invalid = [...toList, ...ccList, ...bccList].find(a => !ADDRESS.test(addressOf(a)))
    if (invalid) return setError(`Not a valid address: ${invalid}`)
    const total = files.reduce((n, f) => n + f.size, 0)
    if (total > MAX_ATTACHMENTS) {
      return setError(`Attachments can be 25 MB in total; these are ${formatSize(total)}.`)
    }
    if (!subject.trim() && !confirm('Send without a subject?')) return
    setSending(true)
    setError('')
    try {
      const result = await api.send(account.id, {
        to: toList, cc: ccList, bcc: bccList, subject, body,
        in_reply_to: data.in_reply_to, references: data.references,
      }, files)
      finished.current = true
      localStorage.removeItem(draftKey)
      onSent(result.refused ?? [])
    } catch (e) {
      // No answer, or a proxy's error page instead of metomail's: the server
      // may have sent the message all the same, and Send again would repeat it.
      const lost = e instanceof api.ApiError && e.kind === '' && (e.status === 0 || e.status >= 500)
      setError(lost
        ? 'The connection broke while sending, so the message may have been sent. ' +
          'Check with a recipient before sending it again.'
        : e instanceof Error ? e.message : 'Sending failed')
    } finally {
      setSending(false)
    }
  }

  if (minimized) {
    return (
      <div className="compose-minimized" onClick={() => setMinimized(false)}>
        <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 18 }}>edit</span>
        <span className="compose-minimized-title">{subject || TITLES[data.mode]}</span>
        <button className="compose-header-btn" aria-label="Close" disabled={sending}
                onClick={e => { e.stopPropagation(); saveDraft(); onClose() }}>
          <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 18 }}>close</span>
        </button>
      </div>
    )
  }

  return (
    <div className="compose-dialog" role="dialog" aria-label={TITLES[data.mode]}
         onKeyDown={e => {
           if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); send() }
           // Not while sending: the dialog must be there to say how it went.
           if (e.key === 'Escape' && !sending) { e.preventDefault(); saveDraft(); onClose() }
         }}>
      <div className="compose-header">
        <span className="compose-title">{TITLES[data.mode]}</span>
        <div className="compose-header-actions">
          <button className="compose-header-btn" onClick={() => setMinimized(true)} aria-label="Minimize">
            <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 18 }}>minimize</span>
          </button>
          <button className="compose-header-btn" onClick={() => { saveDraft(); onClose() }} aria-label="Close"
                  disabled={sending}>
            <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 18 }}>close</span>
          </button>
        </div>
      </div>
      {error && <div className="compose-error" role="alert">{error}</div>}
      {missing && <div className="compose-error" role="alert">{missing}</div>}
      {reattach.length > 0 && (
        <div className="compose-error" role="alert">
          Attach again (a closed draft keeps no files): {reattach.join(', ')}
        </div>
      )}
      <div className="compose-fields">
        <div className="compose-field">
          <label>From</label>
          <span className="compose-from">{account.name ? `${account.name} <${account.email}>` : account.email}</span>
        </div>
        <div className="compose-field">
          <label htmlFor="compose-to">To</label>
          <AddressInput id="compose-to" account={account.id} inputRef={firstField} value={to}
                        onChange={setTo} placeholder="Recipients" />
          {!showCc && <button className="compose-toggle" onClick={() => setShowCc(true)}>Cc</button>}
          {!showBcc && <button className="compose-toggle" onClick={() => setShowBcc(true)}>Bcc</button>}
        </div>
        {showCc && (
          <div className="compose-field">
            <label htmlFor="compose-cc">Cc</label>
            <AddressInput id="compose-cc" account={account.id} value={cc} onChange={setCc} />
          </div>
        )}
        {showBcc && (
          <div className="compose-field">
            <label htmlFor="compose-bcc">Bcc</label>
            <AddressInput id="compose-bcc" account={account.id} value={bcc} onChange={setBcc} />
          </div>
        )}
        <div className="compose-field">
          <label htmlFor="compose-subject">Subject</label>
          <input id="compose-subject" value={subject} onChange={e => setSubject(e.target.value)} />
        </div>
      </div>
      <textarea ref={bodyRef} className="compose-body" value={body} aria-label="Message"
                onChange={e => setBody(e.target.value)} />
      {files.length > 0 && (
        <div className="compose-attachments">
          {files.map((f, i) => (
            <div key={i} className="compose-file-chip">
              <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 14 }}>attach_file</span>
              <span className="compose-file-name" title={f.name}>{f.name}</span>
              <span className="compose-file-size">{formatSize(f.size)}</span>
              <button className="compose-file-remove" aria-label={`Remove ${f.name}`}
                      onClick={() => setFiles(list => list.filter((_, j) => j !== i))}>
                <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 14 }}>close</span>
              </button>
            </div>
          ))}
        </div>
      )}
      <div className="compose-actions">
        <button className="compose-send" onClick={send} disabled={sending || fetching}
                title={fetching ? 'Attaching the original\'s files…' : 'Send (Ctrl+Enter)'}>
          {sending ? 'Sending…' : fetching ? 'Attaching…' : 'Send'}
        </button>
        <button className="compose-action-btn" onClick={() => fileRef.current?.click()} title="Attach files">
          <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 20 }}>attach_file</span>
        </button>
        <input ref={fileRef} type="file" multiple hidden
               onChange={e => {
                 // Copied first: the FileList is live, and clearing the input
                 // (so the same file can be picked again) empties it before
                 // React runs the update; files picked after typing vanished.
                 const picked = Array.from(e.target.files ?? [])
                 e.target.value = ''
                 setFiles(f => [...f, ...picked])
                 setReattach(r => r.filter(n => !picked.some(f => f.name === n)))
               }} />
        <div style={{ flex: 1 }} />
        {/* For a continued draft this drops the edits made here; the draft in Drafts stays. */}
        <button className="compose-action-btn" title={data.mode === 'draft' ? 'Discard changes' : 'Discard'}
                disabled={sending}
                onClick={() => { finished.current = true; localStorage.removeItem(draftKey); onClose() }}>
          <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 20 }}>delete</span>
        </button>
      </div>
    </div>
  )
}
