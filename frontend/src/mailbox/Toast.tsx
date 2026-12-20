import { useCallback, useRef, useState } from 'react'

export interface Toast { text: string; undo?: () => Promise<unknown> }

/** The message at the bottom of the mailbox, with Undo when what it reports can
 *  be undone. A new one replaces it; it goes by itself after 7 s. */
export function useToast() {
  const [toast, setToast] = useState<Toast | null>(null)
  const toastTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

  const notify = useCallback((t: Toast) => {
    setToast(t)
    if (toastTimer.current) clearTimeout(toastTimer.current)
    toastTimer.current = setTimeout(() => setToast(null), 7000)
  }, [])
  const fail = useCallback((e: unknown) => notify({ text: e instanceof Error ? e.message : String(e) }),
                           [notify])
  return { toast, setToast, notify, fail }
}

export function UndoToast({ toast, onClose, onError }: {
  toast: Toast; onClose: () => void; onError: (e: unknown) => void
}) {
  return (
    <div className="undo-toast" role="status">
      <span>{toast.text}</span>
      {toast.undo && (
        <button className="undo-btn" onClick={async () => { onClose(); await toast.undo?.().catch(onError) }}>
          Undo
        </button>
      )}
      <button className="undo-close" onClick={onClose} aria-label="Dismiss">
        <span aria-hidden="true" className="material-icons-outlined" style={{ fontSize: 16 }}>close</span>
      </button>
    </div>
  )
}
