import { useEffect, type Dispatch, type RefObject, type SetStateAction } from 'react'
import type { Thread } from '../api'
import { takesText } from '../util'
import type { useCompose } from './useCompose'
import type { useListActions } from './useListActions'
import type { OpenThreadState } from './useOpenThread'
import type { ThreadRows } from './useThreadList'

interface Options {
  /** The compose dialog, the label picker or a label's menu is open: keys are theirs. */
  paused: boolean
  help: boolean
  setHelp: Dispatch<SetStateAction<boolean>>
  searchRef: RefObject<HTMLInputElement | null>
  canSend: boolean
  rows: ThreadRows
  thread: OpenThreadState
  actions: ReturnType<typeof useListActions>
  composer: Pick<ReturnType<typeof useCompose>, 'openCompose' | 'reply' | 'forward'>
  setPicker: (picker: { x: number; y: number; items: Thread[] }) => void
}

/** Keyboard shortcuts, Gmail style (listed in ShortcutHelp). */
export function useShortcuts({ paused, help, setHelp, searchRef, canSend, rows, thread, actions, composer,
                               setPicker }: Options) {
  const { threads, cursor, setCursor, setChecked } = rows
  const { open, openThread, closeThread, navigate } = thread
  const { perform, toggleStar, targets } = actions
  const { openCompose, reply, forward } = composer

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement
      if (takesText(el)) return
      if (paused || e.ctrlKey || e.metaKey || e.altKey) return
      const k = e.key
      const handled = () => e.preventDefault()
      if (help) {
        // The shortcut list is open: only its own keys, nothing behind it.
        if (k === '?' || k === 'Escape') { handled(); setHelp(false) }
        return
      }
      // Another dialog (Settings) is open over the mailbox: its keys are its own.
      if (document.querySelector('[role="dialog"]')) return
      // Enter and Space on a focused button, link or checkbox belong to that control.
      if ((k === 'Enter' || k === ' ') &&
          el.closest('button, a, summary, input, [role="button"], [role="tab"], [role="link"]')) return
      if (k === '?') { handled(); setHelp(true); return }
      if (k === '/') { handled(); searchRef.current?.focus(); return }
      if (k === 'c' && canSend) { handled(); openCompose({ mode: 'compose' }); return }
      if (k === 'e') { handled(); perform('archive'); return }
      if (k === '#') { handled(); perform('trash'); return }
      if (k === '!') { handled(); perform('spam'); return }
      if (k === 's') { handled(); toggleStar(); return }
      if (k === 'I') { handled(); perform('read'); return }
      if (k === 'U') { handled(); perform('unread'); return }
      if (k === 'l') {
        handled()
        const items = targets()
        if (items.length) setPicker({ x: window.innerWidth / 2 - 140, y: 120, items })
        return
      }
      if (open) {
        const last = open.detail.messages[open.detail.messages.length - 1]
        if (k === 'u' || k === 'Escape') { handled(); closeThread() }
        else if (k === 'j' || k === 'ArrowRight') { handled(); navigate(1) }
        else if (k === 'k' || k === 'ArrowLeft') { handled(); navigate(-1) }
        else if (k === 'r' && canSend && last) { handled(); reply(last, false) }
        else if (k === 'a' && canSend && last) { handled(); reply(last, true) }
        else if (k === 'f' && canSend && last) { handled(); forward(last) }
        return
      }
      if (k === 'j' || k === 'ArrowDown') { handled(); setCursor(i => Math.min(i + 1, threads.length - 1)) }
      else if (k === 'k' || k === 'ArrowUp') { handled(); setCursor(i => Math.max(i - 1, 0)) }
      else if (k === 'o' || k === 'Enter') { handled(); openThread(cursor) }
      else if (k === 'x' && threads[cursor]) {
        handled()
        const id = threads[cursor].thread_id
        setChecked(s => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n })
      }
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  })
}
