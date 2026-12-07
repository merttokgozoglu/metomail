import { useCallback, useEffect, useRef, useState } from 'react'
import { AddressInput } from './AddressInput'
import * as api from './api'
import type { Account } from './api'
import { splitAddresses } from './util'

export interface ComposeData {
  mode: 'compose' | 'reply' | 'reply-all' | 'forward'
  to?: string
  cc?: string
  subject?: string
  body?: string
  in_reply_to?: string
  references?: string
  forwardFrom?: string // message id whose attachments are forwarded
}

interface Props {
  account: Account
  data: ComposeData
  onClose: () => void
  onSent: () => void
}

const TITLES = { compose: 'New message', reply: 'Reply', 'reply-all': 'Reply all', forward: 'Forward' }
const ADDRESS = /^[^@\s<>",;:]+@[^@\s<>",;:]+\.[^@\s<>",;:]+$/

function parseList(value: string): string[] {
  return splitAddresses(value).map(a => a.trim()).filter(Boolean)
}

function bare(address: string): string {
  const m = address.match(/<([^>]+)>/)
  return (m ? m[1] : address).trim()
}

interface Draft { to: string; cc: string; bcc: string; subject: string; body: string }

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
  const draftKey = data.mode === 'compose'
    ? `metomail-draft-${account.id}`
    : `metomail-draft-${account.id}-${data.mode}-${data.in_reply_to ?? data.forwardFrom ?? data.subject ?? ''}`
  const signature = account.signature ? `\n\n-- \n${account.signature}` : ''
  // Resume a local draft, so a closed dialog or tab does not lose it.
  const [draft] = useState(() => loadDraft(draftKey))
  const [initial] = useState(() => ({
    to: data.to ?? '', cc: data.cc ?? '', subject: data.subject ?? '',
    body: signature + (data.body ?? ''),
  }))
  const [to, setTo] = useState(draft?.to ?? data.to ?? '')
  const [cc, setCc] = useState(draft?.cc ?? data.cc ?? '')
  const [bcc, setBcc] = useState(draft?.bcc ?? '')
  const [subject, setSubject] = useState(draft?.subject ?? data.subject ?? '')
  const [body, setBody] = useState(draft?.body ?? (signature + (data.body ?? '')))
  const [showCc, setShowCc] = useState(!!(draft?.cc || data.cc))
  const [showBcc, setShowBcc] = useState(!!draft?.bcc)
  const [files, setFiles] = useState<File[]>([])
  const [sending, setSending] = useState(false)
  const [error, setError] = useState('')
  const [minimized, setMinimized] = useState(false)
  const fileRef = useRef<HTMLInputElement>(null)
  const firstField = useRef<HTMLInputElement>(null)
  const bodyRef = useRef<HTMLTextAreaElement>(null)

  const saveDraft = useCallback(() => {
    const changed = to !== initial.to || cc !== initial.cc || bcc !== '' ||
      subject !== initial.subject || body.trim() !== initial.body.trim()
    try {
      if (changed) localStorage.setItem(draftKey, JSON.stringify({ to, cc, bcc, subject, body }))
      else localStorage.removeItem(draftKey)
    } catch { /* storage full or disabled: the draft lives as long as the dialog */ }
  }, [draftKey, initial, to, cc, bcc, subject, body])

  useEffect(() => {
    const t = setTimeout(saveDraft, 1500)
    return () => clearTimeout(t)
  }, [saveDraft])

  useEffect(() => {
    if (data.mode === 'compose' || data.mode === 'forward') firstField.current?.focus()
    else {
      bodyRef.current?.focus()
      bodyRef.current?.setSelectionRange(0, 0)
    }
  }, [data.mode])

  useEffect(() => {
    if (!data.forwardFrom) return
    const id = data.forwardFrom
    api.attachments(account.id, id).then(async list => {
      const out: File[] = []
      for (const a of list.filter(x => !x.inline || !x.content_id)) {
        const res = await fetch(api.attachmentUrl(account.id, id, a.index))
        if (res.ok) out.push(new File([await res.blob()], a.filename, { type: a.content_type }))
      }
      setFiles(f => [...f, ...out])
    }).catch(() => {})
  }, [account.id, data.forwardFrom])

  const send = async () => {
    const toList = parseList(to)
    const ccList = parseList(cc)
    const bccList = parseList(bcc)
    if (!toList.length) return setError('Add at least one recipient.')
    const invalid = [...toList, ...ccList, ...bccList].find(a => !ADDRESS.test(bare(a)))
    if (invalid) return setError(`Not a valid address: ${invalid}`)
    if (!subject.trim() && !confirm('Send without a subject?')) return
    setSending(true)
    setError('')
    try {
      await api.send(account.id, {
        to: toList, cc: ccList, bcc: bccList, subject, body,
        in_reply_to: data.in_reply_to, references: data.references,
      }, files)
      localStorage.removeItem(draftKey)
      onSent()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Sending failed')
    } finally {
      setSending(false)
    }
  }

  if (minimized) {
    return (
      <div className="compose-minimized" onClick={() => setMinimized(false)}>
        <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 18 }}>edit</span>
        <span className="compose-minimized-title">{subject || TITLES[data.mode]}</span>
        <button className="compose-header-btn" aria-label="Close"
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
           if (e.key === 'Escape') { e.preventDefault(); saveDraft(); onClose() }
         }}>
      <div className="compose-header">
        <span className="compose-title">{TITLES[data.mode]}</span>
        <div className="compose-header-actions">
          <button className="compose-header-btn" onClick={() => setMinimized(true)} aria-label="Minimize">
            <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 18 }}>minimize</span>
          </button>
          <button className="compose-header-btn" onClick={() => { saveDraft(); onClose() }} aria-label="Close">
            <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 18 }}>close</span>
          </button>
        </div>
      </div>
      {error && <div className="compose-error" role="alert">{error}</div>}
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
              <span className="compose-file-name">{f.name}</span>
              <button className="compose-file-remove" aria-label={`Remove ${f.name}`}
                      onClick={() => setFiles(list => list.filter((_, j) => j !== i))}>
                <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 14 }}>close</span>
              </button>
            </div>
          ))}
        </div>
      )}
      <div className="compose-actions">
        <button className="compose-send" onClick={send} disabled={sending} title="Send (Ctrl+Enter)">
          {sending ? 'Sending…' : 'Send'}
        </button>
        <button className="compose-action-btn" onClick={() => fileRef.current?.click()} title="Attach files">
          <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 20 }}>attach_file</span>
        </button>
        <input ref={fileRef} type="file" multiple hidden
               onChange={e => { const list = e.target.files; if (list) setFiles(f => [...f, ...Array.from(list)]); e.target.value = '' }} />
        <div style={{ flex: 1 }} />
        <button className="compose-action-btn" title="Discard"
                onClick={() => { if (data.mode === 'compose') localStorage.removeItem(draftKey); onClose() }}>
          <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 20 }}>delete</span>
        </button>
      </div>
    </div>
  )
}
