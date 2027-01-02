import { useEffect, useRef, useState } from 'react'
import * as api from './api'
import type { Account, Action, AllowedImages, Attachment, CalendarEvent, Message, Preferences,
              ThreadDetail } from './api'
import { fitFrame, frameDocument, prepareFrame } from './messageFrame'
import { avatarColor, displayName, formatMessageDate, formatSize, languageName, linkify,
         shortList } from './util'

interface Props {
  account: Account
  thread: ThreadDetail
  allowed: AllowedImages | null
  translation: Preferences | null
  /** The messages whose attached documents the search found: shown open. */
  foundIn?: string[]
  position: number
  total: number
  folders: string[]
  hiddenLabels: Set<string>
  /** False in Sent and Drafts: Move to Inbox would take your own mail out of them. */
  canMoveToInbox?: boolean
  onBack: () => void
  onPrev: () => void
  onNext: () => void
  onAction: (a: Action) => void
  onStar: () => void
  onLabels: (x: number, y: number) => void
  onMove?: (folder: string) => void
  onReply?: (m: Message) => void
  onReplyAll?: (m: Message) => void
  onForward?: (m: Message) => void
  /** Continue a draft from the Drafts folder in the compose dialog. */
  onEditDraft?: (m: Message) => void
  /** A draft being opened, open, or already sent: Edit draft is off. */
  draftBusy?: (id: string) => boolean
  onAllowedChanged: () => void
}

const SYSTEM = new Set(['unread', 'inbox', 'flagged', 'attachment', 'signed', 'encrypted', 'replied',
                        'passed', 'new', 'sent', 'draft', 'archive'])

export function ThreadView(props: Props) {
  const { account, thread, position, total, onBack, onPrev, onNext, onAction, onStar, onLabels,
          onMove, folders, hiddenLabels, canMoveToInbox = true, foundIn = [] } = props
  const [expanded, setExpanded] = useState<Record<string, boolean>>(() => {
    const last = thread.messages.length - 1
    return Object.fromEntries(thread.messages.map((m, i) =>
      [m.id, i === last || m.tags.includes('unread') || foundIn.includes(m.id)]))
  })
  // In a long conversation, go to the message that has the document.
  const found = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const at = found.current
    if (!at?.parentElement) return
    const go = () => at.scrollIntoView({ block: 'start' })
    go()
    // The messages above get their height only when they have been parsed. Go
    // along with it, until the reader scrolls, and not for long.
    if (typeof ResizeObserver === 'undefined') return
    const grown = new ResizeObserver(go)
    const byReader = ['wheel', 'touchstart', 'pointerdown', 'keydown']
    const stop = () => {
      grown.disconnect()
      clearTimeout(timer)
      for (const e of byReader) window.removeEventListener(e, stop, true)
    }
    const timer = setTimeout(stop, 2000)
    for (const e of byReader) window.addEventListener(e, stop, { capture: true, passive: true })
    grown.observe(at.parentElement)
    return stop
  }, [])
  const firstFound = thread.messages.findIndex(m => foundIn.includes(m.id))
  const [moveOpen, setMoveOpen] = useState(false)
  const tags = new Set(thread.tags)
  const inInbox = tags.has('inbox')
  const inTrash = tags.has('deleted')
  const inSpam = tags.has('spam')
  const labels = thread.tags.filter(t => !SYSTEM.has(t) && !hiddenLabels.has(t))

  return (
    <div className="thread-detail">
      <div className="tv-toolbar">
        <Btn icon="arrow_back" title="Back to list (u)" onClick={onBack} />
        {inInbox && <Btn icon="archive" title="Archive (e)" onClick={() => onAction('archive')} />}
        {!inInbox && !inTrash && !inSpam && canMoveToInbox && (
          <Btn icon="move_to_inbox" title="Move to Inbox" onClick={() => onAction('inbox')} />
        )}
        {inSpam ? <Btn icon="report_off" title="Not spam" onClick={() => onAction('not_spam')} />
                : <Btn icon="report" title="Report spam (!)" onClick={() => onAction('spam')} />}
        {inTrash ? (
          <>
            <Btn icon="restore_from_trash" title="Restore to Inbox" onClick={() => onAction('inbox')} />
            <Btn icon="delete_forever" title="Delete forever" onClick={() => onAction('delete_forever')} />
          </>
        ) : <Btn icon="delete" title="Delete (#)" onClick={() => onAction('trash')} />}
        <span className="tv-sep" />
        <Btn icon="mark_email_unread" title="Mark as unread (Shift+U)" onClick={() => onAction('unread')} />
        <Btn icon={tags.has('flagged') ? 'star' : 'star_border'} title="Star (s)" onClick={onStar} />
        <Btn icon="label" title="Labels (l)" onClick={e => onLabels(e.clientX, e.clientY + 12)} />
        {onMove && (
          <span className="tv-move">
            <Btn icon="drive_file_move" title="Move to folder" onClick={() => setMoveOpen(o => !o)} />
            {moveOpen && (
              <div className="tv-move-menu" role="menu">
                {[...new Set(folders)].map(f => (
                  <button key={f} role="menuitem" onClick={() => { setMoveOpen(false); onMove(f) }}>{f}</button>
                ))}
              </div>
            )}
          </span>
        )}
        <div className="thread-nav">
          <span className="thread-nav-info">{position.toLocaleString()} of {total.toLocaleString()}</span>
          <Btn icon="chevron_left" title="Newer (k)" onClick={onPrev} disabled={position <= 1} />
          <Btn icon="chevron_right" title="Older (j)" onClick={onNext} disabled={position >= total} />
        </div>
      </div>

      <div className="tv-subject">
        <h2>{thread.subject}</h2>
        {labels.map(t => <span key={t} className="tag">{t}</span>)}
      </div>

      <div className="messages-list">
        {thread.messages.map((m, i) => (
          <div key={m.id} ref={i > 0 && i === firstFound ? found : undefined}>
            <MessageCard {...props} account={account} message={m}
                         expanded={!!expanded[m.id]} last={i === thread.messages.length - 1}
                         onToggle={() => setExpanded(e => ({ ...e, [m.id]: !e[m.id] }))} />
          </div>
        ))}
      </div>
    </div>
  )
}

function Btn({ icon, title, onClick, disabled }: {
  icon: string; title: string; onClick: (e: React.MouseEvent) => void; disabled?: boolean
}) {
  return (
    <button className="tv-btn" title={title} aria-label={title} onClick={onClick} disabled={disabled}>
      <span aria-hidden="true" className="material-icons-outlined">{icon}</span>
    </button>
  )
}

const REMOTE = /(?:src|srcset|background|poster)\s*=\s*["']?\s*(?:https?:)?\/\/|url\(\s*["']?\s*(?:https?:)?\/\//i

function senderAllowed(email: string, allowed: AllowedImages | null): boolean {
  if (!allowed || !email) return false
  const domain = email.split('@')[1] || ''
  return allowed.senders.includes(email) ||
    allowed.domains.some(d => domain === d || domain.endsWith(`.${d}`))
}

function MessageCard({ account, message, expanded, last, onToggle, allowed, translation, onReply,
                       onReplyAll, onForward, onEditDraft, draftBusy, onAllowedChanged }: Props & {
  message: Message; expanded: boolean; last: boolean; onToggle: () => void
}) {
  const frame = useRef<HTMLIFrameElement>(null)
  const [showRemote, setShowRemote] = useState(false)
  const [details, setDetails] = useState(false)
  const [menu, setMenu] = useState(false)
  const [translated, setTranslated] = useState<{ html?: string; text?: string; from: string; to: string } | null>(null)
  const [original, setOriginal] = useState(false)
  const [translating, setTranslating] = useState(false)
  const date = formatMessageDate(message.date, message.timestamp)
  const sender = message.sender
  const remoteAllowed = showRemote || senderAllowed(sender.email, allowed)
  const hasRemote = !!message.body_html && REMOTE.test(message.body_html)
  const html = translated?.html && !original ? translated.html : message.body_html
  // A sent draft moved to Trash keeps its draft tag; one in Spam is not yours to send.
  const isDraft = message.tags.includes('draft') && !message.tags.includes('deleted') &&
    !message.tags.includes('spam')
  const editDraft = onEditDraft && isDraft ? () => onEditDraft(message) : undefined

  const translate = async (target: string) => {
    setTranslating(true)
    try {
      const body = message.body_html ? { html: message.body_html, target }
                                     : { text: message.body_text, target }
      const r = await api.translate(body)
      setTranslated({ [message.body_html ? 'html' : 'text']: r.translated, from: r.detected_language,
                      to: target })
      setOriginal(false)
    } catch { /* the banner stays absent; nothing to show */ }
    finally { setTranslating(false) }
  }

  // Automatic translation rules: translate when the detected language matches.
  useEffect(() => {
    const rules = translation?.auto_translate ?? []
    if (!expanded || !rules.length || translated) return
    const sample = (message.body_text || message.body_html.replace(/<[^>]+>/g, ' ')).slice(0, 400)
    if (sample.trim().length < 20) return
    let cancelled = false
    api.translate({ text: sample, target: rules[0].to }).then(r => {
      const rule = rules.find(x => x.from === r.detected_language)
      if (!cancelled && rule) translate(rule.to)
    }).catch(() => {})
    return () => { cancelled = true }
  }, [expanded, message.id]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const iframe = frame.current
    if (!expanded || !iframe || !html) return
    const url = URL.createObjectURL(new Blob([frameDocument(html, remoteAllowed)],
                                             { type: 'text/html;charset=utf-8' }))
    let doc: Document | null = null
    let width = -1
    let raf = 0
    const fit = () => { if (doc) fitFrame(iframe, doc) }
    // Refitted when the message itself changes size (pictures, fonts, an
    // opened <details>) or the pane's width does; never because the frame's
    // height changed, which only fit does.
    const content = new ResizeObserver(fit)
    const pane = new ResizeObserver(entries => {
      const w = entries[entries.length - 1].contentRect.width
      if (w !== width) { width = w; fit() }
    })
    const ready = () => {
      const d = iframe.contentDocument
      if (!d?.body || d.URL !== url || d.readyState === 'loading') return false
      if (d !== doc) {
        doc = d
        prepareFrame(d, {
          height: window.innerHeight, width: d.documentElement.clientWidth,
          dark: !!iframe.contentWindow?.matchMedia('(prefers-color-scheme: dark)').matches,
        })
        d.querySelectorAll('img').forEach(img => img.addEventListener('load', fit))
        content.observe(d.body)
      }
      fit()
      return true
    }
    // Fitted as soon as the message is parsed: the load event waits for every
    // remote picture, and until then a newsletter showed as a sliver.
    const poll = () => { if (!ready()) raf = requestAnimationFrame(poll) }
    iframe.addEventListener('load', ready)
    iframe.src = url
    raf = requestAnimationFrame(poll)
    pane.observe(iframe)
    return () => {
      cancelAnimationFrame(raf)
      iframe.removeEventListener('load', ready)
      content.disconnect()
      pane.disconnect()
      URL.revokeObjectURL(url)
    }
  }, [expanded, html, remoteAllowed])

  const snippet = (message.body_text || '').replace(/\s+/g, ' ').trim().slice(0, 140)

  if (!expanded) {
    return (
      <div className="msg-card msg-collapsed" onClick={onToggle} role="button" tabIndex={0}
           aria-expanded={false} aria-label={`Message from ${displayName(sender)}, ${date.short}`}
           onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onToggle() } }}>
        <div className="msg-header-collapsed">
          <div className="msg-avatar" style={{ background: avatarColor(sender.email) }}>
            {displayName(sender).charAt(0).toUpperCase()}
          </div>
          <span className="msg-from">{displayName(sender)}</span>
          <span className="msg-snippet">{snippet}</span>
          <span className="msg-date-collapsed">{date.short}</span>
        </div>
      </div>
    )
  }

  return (
    <div className="msg-card msg-expanded">
      <div className="msg-header-expanded">
        <div className="msg-avatar" style={{ background: avatarColor(sender.email) }}>
          {displayName(sender).charAt(0).toUpperCase()}
        </div>
        <div className="msg-sender-block">
          <div className="msg-sender-line">
            <span className="msg-from">{displayName(sender)}</span>
            <span className="msg-email">&lt;{sender.email}&gt;</span>
          </div>
          <button className="msg-to-line" onClick={() => setDetails(d => !d)}>
            to {shortList(message.to_list) || 'undisclosed recipients'}
            <span aria-hidden="true" className="material-icons-outlined msg-details-arrow">arrow_drop_down</span>
          </button>
          {details && (
            <div className="msg-details-popup">
              <table><tbody>
                <tr><td>from:</td><td>{message.from}</td></tr>
                {message.reply_to && <tr><td>reply-to:</td><td>{message.reply_to}</td></tr>}
                <tr><td>to:</td><td>{message.to}</td></tr>
                {message.cc && <tr><td>cc:</td><td>{message.cc}</td></tr>}
                <tr><td>date:</td><td>{date.full}</td></tr>
                <tr><td>subject:</td><td>{message.subject}</td></tr>
              </tbody></table>
            </div>
          )}
        </div>
        <div className="msg-header-right">
          <span className="msg-date" title={date.full}>
            {date.short}{date.relative && <span className="msg-date-relative"> ({date.relative})</span>}
          </span>
          <div className="msg-header-actions">
            {onReply && <Btn icon="reply" title="Reply (r)" onClick={() => onReply(message)} />}
            <span className="tv-move">
              <Btn icon="more_vert" title="More" onClick={() => setMenu(m => !m)} />
              {menu && (
                <div className="tv-move-menu right" role="menu" onClick={() => setMenu(false)}>
                  {onReplyAll && <button onClick={() => onReplyAll(message)}>Reply all</button>}
                  {onForward && <button onClick={() => onForward(message)}>Forward</button>}
                  {translation && (
                    <button onClick={() => translate(translation.translation_target)} disabled={translating}>
                      Translate to {languageName(translation.translation_target)}
                    </button>
                  )}
                  <a href={api.rawMessageUrl(account.id, message.id)} download="message.eml">
                    Download original (.eml)
                  </a>
                  <button onClick={onToggle}>Collapse</button>
                </div>
              )}
            </span>
          </div>
        </div>
      </div>

      {hasRemote && !remoteAllowed && (
        <div className="img-banner">
          <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 16 }}>hide_image</span>
          <span>Remote images are hidden to protect your privacy.</span>
          <button onClick={() => setShowRemote(true)}>Show images</button>
          <button onClick={async () => {
            await api.updateImagePolicy({ add_senders: [sender.email] })
            setShowRemote(true)
            onAllowedChanged()
          }}>Always show from {sender.email}</button>
        </div>
      )}

      {message.calendar_events?.map((ev, i) => <CalendarCard key={i} event={ev} />)}

      {translated && (
        <div className="translate-banner">
          <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 18 }}>translate</span>
          <span className="translate-title">
            {original ? `Original (${languageName(translated.from)})`
                      : `Translated from ${languageName(translated.from)} to ${languageName(translated.to)}`}
          </span>
          <button className="translate-link" onClick={() => setOriginal(o => !o)}>
            {original ? 'Show translation' : 'Show original'}
          </button>
        </div>
      )}

      <div className="msg-body">
        {html ? (
          // Never add allow-scripts: message HTML is untrusted. allow-same-origin
          // lets the parent measure the height; without scripts it grants nothing
          // to the message itself.
          <iframe ref={frame} title={`Message from ${displayName(sender)}`}
                  sandbox="allow-same-origin allow-popups allow-popups-to-escape-sandbox"
                  referrerPolicy="no-referrer" />
        ) : (
          <div className="msg-body-text">
            <Linkified text={translated?.text && !original ? translated.text : message.body_text} />
          </div>
        )}
      </div>

      {message.has_attachment && <Attachments account={account.id} messageId={message.id} />}

      {((last && (onReply || onForward)) || editDraft) && (
        <div className="msg-reply-bar">
          {editDraft && <button className="msg-reply-btn" onClick={editDraft} disabled={draftBusy?.(message.id)}>
            <span aria-hidden="true" className="material-icons-outlined">edit</span>Edit draft</button>}
          {last && onReply && <button className="msg-reply-btn" onClick={() => onReply(message)}>
            <span aria-hidden="true" className="material-icons-outlined">reply</span>Reply</button>}
          {last && onReplyAll && <button className="msg-reply-btn" onClick={() => onReplyAll(message)}>
            <span aria-hidden="true" className="material-icons-outlined">reply_all</span>Reply all</button>}
          {last && onForward && <button className="msg-reply-btn" onClick={() => onForward(message)}>
            <span aria-hidden="true" className="material-icons-outlined">forward</span>Forward</button>}
        </div>
      )}
    </div>
  )
}

function Attachments({ account, messageId }: { account: string; messageId: string }) {
  const [items, setItems] = useState<Attachment[] | null>(null)
  useEffect(() => {
    api.attachments(account, messageId).then(setItems).catch(() => setItems([]))
  }, [account, messageId])
  const files = (items ?? []).filter(a => !a.inline || !a.content_id)
  if (!files.length) return null
  return (
    <div className="attachment-list">
      <div className="attachment-label">
        <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 16 }}>attach_file</span>
        {files.length} attachment{files.length > 1 ? 's' : ''}
      </div>
      <div className="attachment-chips">
        {files.map(a => (
          <a key={a.index} className="attachment-chip" href={api.attachmentUrl(account, messageId, a.index)}
             download={a.filename} title={`${a.filename} (${formatSize(a.size)})`}>
            <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 16 }}>
              {a.content_type.startsWith('image/') ? 'image'
                : a.content_type === 'application/pdf' ? 'picture_as_pdf' : 'description'}
            </span>
            <span className="attachment-name">{a.filename}</span>
            <span className="attachment-size">{formatSize(a.size)}</span>
          </a>
        ))}
      </div>
    </div>
  )
}

function CalendarCard({ event }: { event: CalendarEvent }) {
  const start = event.start ? new Date(event.start) : null
  const end = event.end ? new Date(event.end) : null
  const valid = start && !isNaN(start.getTime())
  let when = ''
  if (valid && start) {
    const day = start.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric',
                                                      year: 'numeric' })
    when = event.all_day ? day
      : `${day}, ${start.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })}` +
        (end && !isNaN(end.getTime())
          ? ` – ${end.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })}` : '')
  }
  const cancelled = event.status?.toUpperCase() === 'CANCELLED'
  return (
    <div className={`calendar-event-card ${cancelled ? 'cancelled' : ''}`}>
      {valid && start && (
        <div className="calendar-date-block">
          <span className="calendar-month">{start.toLocaleDateString(undefined, { month: 'short' })}</span>
          <span className="calendar-day">{start.getDate()}</span>
          <span className="calendar-weekday">{start.toLocaleDateString(undefined, { weekday: 'short' })}</span>
        </div>
      )}
      <div className="calendar-details">
        <div className="calendar-summary">
          {cancelled && <span className="calendar-cancelled-badge">Cancelled</span>}
          {event.summary}
        </div>
        {when && <div className="calendar-detail-row"><span className="calendar-label">When</span><span>{when}</span></div>}
        {event.location && <div className="calendar-detail-row"><span className="calendar-label">Where</span><span>{event.location}</span></div>}
        {event.organizer && <div className="calendar-detail-row"><span className="calendar-label">Who</span><span>{event.organizer}</span></div>}
      </div>
    </div>
  )
}

/** Plain-text mail with its web and mailto links clickable. Only http(s) and
 *  mailto become links (a sender's "javascript:" stays text); React escapes
 *  everything else. */
export function Linkified({ text }: { text: string }) {
  return <>{linkify(text).map((part, i) => typeof part === 'string' ? part : (
    <a key={i} href={part.href} target="_blank" rel="noopener noreferrer nofollow">{part.text}</a>
  ))}</>
}
