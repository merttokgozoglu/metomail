import * as api from '../api'
import type { SidebarLabel } from '../api'

/** A label's menu from the sidebar: where it shows, rename, remove. */
export function LabelMenu({ account, menu, onClose, onChanged, onError }: {
  account: string; menu: { label: SidebarLabel; x: number; y: number }
  onClose: () => void; onChanged: () => void; onError: (e: unknown) => void
}) {
  const { label } = menu
  const set = (key: string, value: string) =>
    api.setLabelSetting(account, label.name, key, value).then(onChanged).catch(onError)
  const top = Math.min(menu.y, window.innerHeight - 330)
  const left = Math.min(menu.x, window.innerWidth - 230)
  return (
    <>
      <div className="label-context-backdrop" onClick={onClose} />
      <div className="label-context-menu" style={{ top, left }} role="menu">
        <div className="label-context-title">{label.name}</div>
        <div className="label-context-section">In label list</div>
        {(['show', 'unread', 'hide'] as const).map(v => (
          <button key={v} className={`label-context-item ${label.visibility === v ? 'active' : ''}`}
                  onClick={() => set('list_visibility', v)}>
            {v === 'show' ? 'Show' : v === 'unread' ? 'Show if unread' : 'Hide'}
          </button>
        ))}
        <div className="label-context-divider" />
        <div className="label-context-section">In message list</div>
        {(['show', 'hide'] as const).map(v => (
          <button key={v} className={`label-context-item ${label.message_visibility === v ? 'active' : ''}`}
                  onClick={() => set('message_visibility', v)}>
            {v === 'show' ? 'Show' : 'Hide'}
          </button>
        ))}
        <div className="label-context-divider" />
        <button className="label-context-item" onClick={() => {
          const name = prompt('Rename label', label.name)?.trim()
          if (name && name !== label.name) api.renameLabel(account, label.name, name).then(onChanged).catch(onError)
        }}>Rename…</button>
        <button className="label-context-item danger" onClick={() => {
          if (confirm(`Remove the label "${label.name}" from every message? Messages stay where they are.`)) {
            api.deleteLabel(account, label.name).then(onChanged).catch(onError)
          }
        }}>Remove label</button>
      </div>
    </>
  )
}
