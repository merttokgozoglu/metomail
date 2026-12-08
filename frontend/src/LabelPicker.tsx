import { useMemo, useState } from 'react'

interface Props {
  x: number
  y: number
  labels: string[]
  applied: Set<string>
  onApply: (add: string[], remove: string[]) => void
  onClose: () => void
  /** Labels stay in metomail: plain IMAP has no labels (only Gmail's reach the server). */
  localOnly?: boolean
}

/** Choose labels for the selected conversations, or create a new one. */
export function LabelPicker({ x, y, labels, applied, onApply, onClose, localOnly }: Props) {
  const [filter, setFilter] = useState('')
  const [state, setState] = useState<Record<string, boolean>>(
    () => Object.fromEntries(labels.map(l => [l, applied.has(l)])))
  const shown = useMemo(() => {
    const f = filter.trim().toLowerCase()
    return labels.filter(l => l.toLowerCase().includes(f))
  }, [labels, filter])
  const fresh = filter.trim() && !labels.some(l => l.toLowerCase() === filter.trim().toLowerCase())

  const apply = () => {
    const add = Object.entries(state).filter(([l, on]) => on && !applied.has(l)).map(([l]) => l)
    const remove = Object.entries(state).filter(([l, on]) => !on && applied.has(l)).map(([l]) => l)
    if (fresh) add.push(filter.trim())
    if (add.length || remove.length) onApply(add, remove)
    else onClose()
  }

  return (
    <>
      <div className="label-context-backdrop" onClick={onClose} />
      <div className="label-picker" style={{ top: Math.min(y, window.innerHeight - 360),
                                             left: Math.min(x, window.innerWidth - 300) }}
           role="dialog" aria-label="Labels"
           onKeyDown={e => { if (e.key === 'Escape') onClose(); if (e.key === 'Enter') apply() }}>
        <input autoFocus placeholder="Filter or create a label" value={filter}
               onChange={e => setFilter(e.target.value)} />
        <div className="label-picker-list">
          {shown.map(l => (
            <label key={l} className="label-picker-item">
              <input type="checkbox" checked={!!state[l]}
                     onChange={e => setState(s => ({ ...s, [l]: e.target.checked }))} />
              {l}
            </label>
          ))}
          {fresh && <div className="label-picker-new">Create “{filter.trim()}”</div>}
          {!shown.length && !fresh && <div className="muted small">No labels yet.</div>}
        </div>
        {localOnly && (
          <div className="muted small label-picker-note">
            Labels stay in metomail; this server has none. Use Move to file into a server folder.
          </div>
        )}
        <div className="form-actions">
          <button className="btn-secondary" onClick={onClose}>Cancel</button>
          <button className="btn-primary" onClick={apply}>Apply</button>
        </div>
      </div>
    </>
  )
}
