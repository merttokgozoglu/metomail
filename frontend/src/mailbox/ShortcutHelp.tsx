// The keys useShortcuts handles.
const SHORTCUTS: [string, string][] = [
  ['j / k', 'Next / previous conversation'], ['o or Enter', 'Open'], ['u or Esc', 'Back to list'],
  ['x', 'Select conversation'], ['e', 'Archive'], ['#', 'Delete'], ['!', 'Report spam'],
  ['s', 'Star'], ['Shift+I / Shift+U', 'Mark read / unread'], ['l', 'Labels'],
  ['c', 'Compose'], ['r / a / f', 'Reply / reply all / forward'], ['/', 'Search'], ['?', 'This help'],
]

export function ShortcutHelp({ onClose }: { onClose: () => void }) {
  return (
    <div className="settings-overlay" onClick={onClose}>
      <div className="shortcut-help" role="dialog" aria-label="Keyboard shortcuts" onClick={e => e.stopPropagation()}>
        <div className="settings-header">
          <h2>Keyboard shortcuts</h2>
          <button className="btn-icon" onClick={onClose} aria-label="Close">
            <span aria-hidden="true" className="material-icons-outlined">close</span>
          </button>
        </div>
        <table>
          <tbody>
            {SHORTCUTS.map(([k, d]) => <tr key={k}><td><kbd>{k}</kbd></td><td>{d}</td></tr>)}
          </tbody>
        </table>
      </div>
    </div>
  )
}
