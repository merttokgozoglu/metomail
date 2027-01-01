// Small, dependency-free helpers shared by the UI.

import type { Address } from './api'

export function emailOf(header: string): string {
  const m = header.match(/<([^>]+)>/)
  return (m ? m[1] : header).trim().toLowerCase()
}

export function nameOf(header: string): string {
  const m = header.match(/^\s*"?([^"<]+?)"?\s*</)
  if (m && m[1].trim()) return m[1].trim()
  return emailOf(header).split('@')[0]
}

export function domainOf(header: string): string {
  return emailOf(header).split('@')[1] || ''
}

/** Split an address list header, respecting quoted display names. */
export function splitAddresses(header: string): string[] {
  const out: string[] = []
  let current = ''
  let quoted = false
  let angle = false
  for (const ch of header) {
    if (ch === '"') quoted = !quoted
    else if (ch === '<') angle = true
    else if (ch === '>') angle = false
    if (ch === ',' && !quoted && !angle) {
      if (current.trim()) out.push(current.trim())
      current = ''
    } else {
      current += ch
    }
  }
  if (current.trim()) out.push(current.trim())
  return out
}

export function addressList(header: string): string[] {
  return splitAddresses(header).map(emailOf).filter(Boolean)
}

export function shortRecipients(header: string): string {
  const names = splitAddresses(header).map(nameOf)
  if (names.length <= 2) return names.join(', ')
  return `${names[0]}, ${names[1]} +${names.length - 2}`
}

const REPLY_PREFIX = /^\s*((re|aw|sv|antw|ynt|odp|rif|vs)\s*:\s*)+/i
const FORWARD_PREFIX = /^\s*((fwd?|wg|tr|rv|i̇lt|enc|doorst)\s*:\s*)+/i

/** A subject on one line: a sender's U+2028, NEL or vertical tab is invisible
 *  in the field and made sending fail. */
function oneLine(subject: string): string {
  // Exactly the line breaks of Python's str.splitlines, which the server refuses.
  // eslint-disable-next-line no-control-regex
  return subject.replace(/[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]+/g, ' ')
}

export function replySubject(subject: string): string {
  const s = oneLine(subject)
  return REPLY_PREFIX.test(s) ? s : `Re: ${s}`
}

export function forwardSubject(subject: string): string {
  const s = oneLine(subject)
  return FORWARD_PREFIX.test(s) ? s : `Fwd: ${s}`
}

/** Whether a message id can go into In-Reply-To and References: the rule the
 *  server applies (text on both sides of the last "@", no space or brackets). */
export function usableMessageId(id: string): boolean {
  const at = id.lastIndexOf('@')
  return at > 0 && at < id.length - 1 && id.length <= 250 && !/[\s<>]/.test(id) &&
    !id.startsWith('notmuch-sha1-')
}

interface Replied { sender: Address; to_list: Address[]; cc_list: Address[]; reply_to_list: Address[] }

/** Who a reply goes to. To a message you sent: its recipients again, not
 *  yourself. Otherwise every Reply-To address, or else the sender. Reply all
 *  adds the other recipients. Never you, never twice (case-insensitive). */
export function replyRecipients(msg: Replied, me: string, all: boolean): { to: string[]; cc: string[] } {
  const seen = new Set([me.toLowerCase()])
  const take = (list: Address[]) => list.map(a => a.email).filter(a => {
    const key = a.toLowerCase()
    if (!a || seen.has(key)) return false
    seen.add(key)
    return true
  })
  const fromMe = msg.sender.email.toLowerCase() === me.toLowerCase()
  const primary = fromMe ? msg.to_list : msg.reply_to_list.length ? msg.reply_to_list : [msg.sender]
  const to = take(primary)
  const cc = all ? take(fromMe ? msg.cc_list : [...msg.to_list, ...msg.cc_list]) : []
  // A note to yourself: back to yourself.
  return { to: to.length ? to : [msg.sender.email], cc }
}

export function quoteBody(from: string, date: string, body: string): string {
  const quoted = body.split('\n').map(l => `> ${l}`).join('\n')
  return `\n\nOn ${date}, ${from} wrote:\n${quoted}`
}

export function forwardBody(from: string, date: string, subject: string, to: string, body: string) {
  return `\n\n---------- Forwarded message ---------\nFrom: ${from}\nDate: ${date}\n` +
    `Subject: ${subject}\nTo: ${to}\n\n${body}`
}

export function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

export function formatDuration(seconds: number): string {
  if (seconds < 60) return `${Math.round(seconds)}s`
  const m = Math.floor(seconds / 60)
  if (m < 60) return `${m}m ${Math.round(seconds % 60)}s`
  return `${Math.floor(m / 60)}h ${m % 60}m`
}

/** Seconds left, no more precise than an estimate is. */
export function timeLeft(seconds: number): string {
  if (seconds < 10) return 'a few seconds left'
  if (seconds < 55) return `about ${Math.round(seconds / 5) * 5} seconds left`
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return `about ${Math.max(1, minutes)} min left`
  const hours = Math.round(minutes / 60)
  return hours < 48 ? `about ${hours} h left` : `about ${Math.round(hours / 24)} days left`
}

export function formatMessageDate(dateStr: string, timestamp?: number) {
  const d = timestamp ? new Date(timestamp * 1000) : new Date(dateStr)
  if (isNaN(d.getTime())) return { short: dateStr, full: dateStr, relative: '' }
  const now = new Date()
  const minutes = Math.floor((now.getTime() - d.getTime()) / 60000)
  let relative = ''
  if (minutes < 1) relative = 'just now'
  else if (minutes < 60) relative = `${minutes} min ago`
  else if (minutes < 1440) relative = `${Math.floor(minutes / 60)} h ago`
  else if (minutes < 43200) relative = `${Math.floor(minutes / 1440)} d ago`
  const time = d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })
  const sameDay = d.toDateString() === now.toDateString()
  const sameYear = d.getFullYear() === now.getFullYear()
  const short = sameDay ? time
    : d.toLocaleDateString(undefined, sameYear ? { month: 'short', day: 'numeric' }
                                               : { month: 'short', day: 'numeric', year: 'numeric' })
  const full = d.toLocaleString(undefined, { weekday: 'short', month: 'short', day: 'numeric',
                                             year: 'numeric', hour: 'numeric', minute: '2-digit' })
  return { short, full, relative }
}

const AVATAR_COLORS = ['#e57373', '#f06292', '#ba68c8', '#9575cd', '#7986cb', '#64b5f6',
                       '#4fc3f7', '#4dd0e1', '#4db6ac', '#81c784', '#aed581', '#ffb74d',
                       '#ff8a65', '#a1887f']

export function avatarColor(seed: string): string {
  let hash = 0
  for (let i = 0; i < seed.length; i++) hash = seed.charCodeAt(i) + ((hash << 5) - hash)
  return AVATAR_COLORS[Math.abs(hash) % AVATAR_COLORS.length]
}

export function initialOf(header: string): string {
  return (nameOf(header).charAt(0) || '?').toUpperCase()
}

const LANGUAGES: Record<string, string> = {
  ar: 'Arabic', bg: 'Bulgarian', ca: 'Catalan', cs: 'Czech', da: 'Danish', de: 'German',
  el: 'Greek', en: 'English', es: 'Spanish', et: 'Estonian', fa: 'Persian', fi: 'Finnish',
  fr: 'French', he: 'Hebrew', hi: 'Hindi', hu: 'Hungarian', id: 'Indonesian', it: 'Italian',
  ja: 'Japanese', ko: 'Korean', lt: 'Lithuanian', lv: 'Latvian', nb: 'Norwegian', nl: 'Dutch',
  pl: 'Polish', pt: 'Portuguese', ro: 'Romanian', ru: 'Russian', sk: 'Slovak', sl: 'Slovenian',
  sv: 'Swedish', th: 'Thai', tr: 'Turkish', uk: 'Ukrainian', vi: 'Vietnamese', zh: 'Chinese',
}

export function languageName(code: string): string {
  return LANGUAGES[code] || code.toUpperCase()
}

export const LANGUAGE_CODES = Object.keys(LANGUAGES)

/** Display name for a parsed address; never derived from the raw header. */
export function displayName(a: { name: string; email: string }): string {
  return a.name || a.email.split('@')[0] || a.email
}

export function shortList(list: { name: string; email: string }[]): string {
  const names = list.map(displayName)
  if (names.length <= 2) return names.join(', ')
  return `${names[0]}, ${names[1]} +${names.length - 2}`
}

/** A list date in the reader's own time zone and locale. notmuch's
 *  date_relative is computed on the server, in the container's zone (UTC),
 *  so it was hours off for most people. */
export function formatListDate(timestamp: number, now: Date = new Date(), locale?: string): string {
  if (!timestamp) return ''
  const d = new Date(timestamp * 1000)
  const day = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime()
  const days = Math.round((day(now) - day(d)) / 86_400_000)
  const time = d.toLocaleTimeString(locale, { hour: '2-digit', minute: '2-digit' })
  if (days === 0) return time
  if (days === 1) return `Yest. ${time}`
  if (days > 1 && days < 7) return `${d.toLocaleDateString(locale, { weekday: 'short' })} ${time}`
  if (d.getFullYear() === now.getFullYear()) {
    return d.toLocaleDateString(locale, { month: 'short', day: 'numeric' })
  }
  return d.toLocaleDateString(locale, { year: 'numeric', month: 'short', day: 'numeric' })
}

// Inputs that take no typed text: a key pressed on them is a shortcut.
const NOT_TYPED = new Set(['checkbox', 'radio', 'button', 'submit', 'reset', 'range', 'color', 'file', 'image'])

/** Whether keys pressed on ``el`` are typing. Any input used to count, so
 *  after ticking a conversation's checkbox, e or # did nothing. */
export function takesText(el: EventTarget | null): boolean {
  if (!(el instanceof HTMLElement)) return false
  if (el.isContentEditable || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT') return true
  return el instanceof HTMLInputElement && !NOT_TYPED.has(el.type)
}

const LINK = /\b(?:https?:\/\/|mailto:)[^\s<>"']+/gi
// A link's last characters are usually the sentence's, not the URL's.
const TRAILING = /[.,;:!?)\]}'"]+$/

export type LinkPart = string | { href: string; text: string }

/** Plain text split into text and http(s)/mailto links. */
export function linkify(text: string): LinkPart[] {
  const out: LinkPart[] = []
  let last = 0
  for (const m of text.matchAll(LINK)) {
    let url = m[0]
    const trail = TRAILING.exec(url)?.[0] ?? ''
    // Keep a closing bracket that closes one inside the URL (Wikipedia style).
    const keep = trail.startsWith(')') && url.slice(0, -trail.length).includes('(') ? 1 : 0
    url = url.slice(0, url.length - trail.length + keep)
    const start = m.index ?? 0
    if (start > last) out.push(text.slice(last, start))
    out.push({ href: url, text: url })
    last = start + url.length
  }
  if (last < text.length) out.push(text.slice(last))
  return out
}
