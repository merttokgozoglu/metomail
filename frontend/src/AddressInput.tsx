import { useEffect, useId, useRef, useState, type Ref } from 'react'
import * as api from './api'

type Suggestion = { name: string; address: string }

/** Where the address being typed starts: after the last comma or semicolon. */
function tokenStart(value: string): number {
  return Math.max(value.lastIndexOf(','), value.lastIndexOf(';')) + 1
}

/** A display name as RFC 5322 allows it: quoted when it holds a comma, an @,
 *  brackets or other specials. Unquoted, "Doe, John" split into two
 *  recipients and "Bob [Sales]" made the server drop the whole field. */
export function quotedName(name: string): string {
  const clean = name.replace(/["\\]/g, '').trim()
  return /[()<>[\]:;@,.]/.test(clean) ? `"${clean}"` : clean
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
