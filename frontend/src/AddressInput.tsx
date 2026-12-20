import { useEffect, useId, useRef, useState, type Ref } from 'react'
import * as api from './api'

type Suggestion = { name: string; address: string }

/** Where the address being typed starts: after the last comma or semicolon. */
function tokenStart(value: string): number {
  return Math.max(value.lastIndexOf(','), value.lastIndexOf(';')) + 1
}

/** A display name as RFC 5322 allows it: quoted when it holds a comma, an @,
 *  brackets, a quote or other specials, with its quotes and backslashes
 *  escaped. Unquoted, "Doe, John" split into two recipients and "Bob
 *  [Sales]" made the server drop the whole field. A name that comes quoted
 *  already is read first, so it is not quoted twice. */
export function quotedName(name: string): string {
  let clean = name.trim()
  const quoted = clean.match(/^"((?:[^"\\]|\\.)*)"$/)
  if (quoted) clean = quoted[1].replace(/\\(.)/g, '$1').trim()
  return /[()<>[\]:;@,."\\]/.test(clean) ? `"${clean.replace(/["\\]/g, '\\$&')}"` : clean
}

/** The recipients in a field, one entry per person. Commas, semicolons (how
 *  Outlook copies a list) and line breaks separate them, outside quotes and
 *  angle brackets; so does the end of a "Name <address>". A pasted column
 *  arrives with its line breaks turned into spaces, so a run of bare
 *  addresses separated by spaces is split too. */
export function splitRecipients(value: string): string[] {
  const out: string[] = []
  let current = ''
  let quoted = false
  let angle = false
  const push = () => {
    const entry = current.trim()
    current = ''
    if (!entry) return
    const words = entry.split(/\s+/)
    if (!/["<]/.test(entry) && words.length > 1 && words.every(w => w.includes('@'))) out.push(...words)
    else out.push(entry)
  }
  for (let i = 0; i < value.length; i++) {
    const ch = value[i]
    if (quoted) {
      current += ch
      if (ch === '\\' && i + 1 < value.length) current += value[++i]
      else if (ch === '"') quoted = false
    } else if (angle) {
      current += ch
      if (ch === '>') { angle = false; push() }
    } else if (ch === ',' || ch === ';' || ch === '\n' || ch === '\r') {
      push()
    } else {
      current += ch
      if (ch === '"') quoted = true
      else if (ch === '<') angle = true
    }
  }
  push()
  return out
}

/** Recipients as a field holds them, separated by commas, each display name
 *  made safe by quotedName. Left as they came, a name with a stray quote
 *  (Joe 12" Pizza) swallowed the recipients after it, and one with a comma
 *  split in two. */
export function joinRecipients(list: string[]): string {
  return list.map(entry => {
    const e = entry.trim()
    // The last <address>: a name may hold brackets of its own.
    const m = e.match(/^(.*?)\s*<([^<>]*)>\s*$/)
    // No address (a draft left unfinished): its quotes go, so it stays one
    // entry, which Send then names as not an address.
    if (!m) return e.replace(/"/g, '').trim()
    const name = quotedName(m[1])
    const address = m[2].trim()
    return name && name !== '""' ? `${name} <${address}>` : address
  }).filter(Boolean).join(', ')
}

/** The address of one entry: inside its angle brackets, or the entry itself.
 *  Brackets inside a quoted name do not count. */
export function addressOf(entry: string): string {
  const unquoted = entry.replace(/"(?:[^"\\]|\\.)*"/g, '""').trim()
  const m = unquoted.match(/^[^<>]*<([^<>]*)>$/)
  return (m ? m[1] : unquoted).trim()
}

/** ``value`` with the address being typed replaced by ``s``. */
export function withSuggestion(value: string, s: Suggestion): string {
  const head = value.slice(0, tokenStart(value))
  const name = s.name ? quotedName(s.name) : ''
  const entry = name ? `${name} <${s.address}>` : s.address
  return `${head ? head.replace(/\s*$/, ' ') : ''}${entry}, `
}

/** A recipient field that suggests people you write to, then people who
 *  write to you (a WAI-ARIA combobox: arrows choose, Enter or Tab take,
 *  Escape closes the list only). */
export function AddressInput({ id, account, value, onChange, inputRef, placeholder }: {
  id: string; account: string; value: string; onChange: (v: string) => void
  inputRef?: Ref<HTMLInputElement>; placeholder?: string
}) {
  const [items, setItems] = useState<Suggestion[]>([])
  const [active, setActive] = useState(0)
  const listId = useId()
  const token = value.slice(tokenStart(value)).trim()
  const latest = useRef('')

  useEffect(() => {
    latest.current = token
    if (token.length < 2) return
    const t = setTimeout(() => {
      api.addresses(account, token).then(found => {
        if (latest.current !== token) return
        const taken = value.toLowerCase()
        setItems(found.filter(s => !taken.includes(s.address.toLowerCase())))
        setActive(0)
      }).catch(() => setItems([]))
    }, 150)
    return () => clearTimeout(t)
  }, [account, token, value])

  const open = token.length >= 2 && items.length > 0
  const take = (s: Suggestion) => {
    onChange(withSuggestion(value, s))
    setItems([])
  }

  return (
    <div className="address-input">
      <input id={id} ref={inputRef} value={value} placeholder={placeholder} autoComplete="off"
             role="combobox" aria-autocomplete="list" aria-expanded={open} aria-controls={listId}
             aria-activedescendant={open ? `${listId}-${active}` : undefined}
             onChange={e => onChange(e.target.value)}
             onBlur={() => setTimeout(() => setItems([]), 150)}
             onKeyDown={e => {
               if (!open) return
               if (e.key === 'ArrowDown') { e.preventDefault(); setActive(i => (i + 1) % items.length) }
               else if (e.key === 'ArrowUp') { e.preventDefault(); setActive(i => (i - 1 + items.length) % items.length) }
               else if (e.key === 'Enter' || e.key === 'Tab') { e.preventDefault(); take(items[active]) }
               else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); setItems([]) }
             }} />
      {open && (
        <ul className="address-suggestions" role="listbox" id={listId}>
          {items.map((s, i) => (
            <li key={s.address} id={`${listId}-${i}`} role="option" aria-selected={i === active}
                className={i === active ? 'active' : ''}
                onMouseDown={e => { e.preventDefault(); take(s) }}>
              {s.name && <span className="address-name">{s.name}</span>}
              <span className="address-email">{s.address}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
