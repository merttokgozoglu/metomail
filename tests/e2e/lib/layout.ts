/** Layout invariants a real browser can see and jsdom cannot.
 *
 *  Each check runs in the page and returns a list of human-readable problems,
 *  so a failure says what broke ("message frame 1 grew 812 → 4,210 px"),
 *  not just that a number differed. */
import { expect, type Locator, type Page } from '@playwright/test'

/** Scroll containers of the app shell, outermost first. */
const PANES = ['main.thread-list-container', '.thread-detail', '.thread-list']
/** Containers that must never be wider than the space they get. */
const SHELL = ['.app', '.header', '.main', ...PANES, '.tv-toolbar', '.messages-list', '.msg-card',
               '.msg-body', '.thread-list-toolbar']

/** Expand every collapsed message of the open conversation, so every one is
 *  checked whatever the read state left expanded. */
export async function expandAll(page: Page): Promise<void> {
  const collapsed = page.locator('.msg-collapsed')
  for (let n = await collapsed.count(); n > 0; n = await collapsed.count()) {
    // Not click(): that waits for the card to stop moving, and a growing
    // message frame below or above it is one of the bugs under test.
    await collapsed.first().dispatchEvent('click')
    await expect(collapsed).toHaveCount(n - 1)
  }
}

/** Wait until every expanded message has rendered to its end marker: a frame
 *  loaded with `#e2e-end` and all its images settled, or a text body with
 *  "E2E-END". */
export async function waitForBodies(page: Page): Promise<void> {
  await page.waitForFunction(() => {
    const cards = [...document.querySelectorAll('.msg-expanded')]
    return cards.length > 0 && cards.every(card => {
      const frame = card.querySelector<HTMLIFrameElement>('.msg-body iframe')
      if (frame) {
        const doc = frame.contentDocument
        return !!doc && doc.readyState === 'complete' && !!doc.getElementById('e2e-end') &&
          [...doc.images].every(img => img.complete)
      }
      return !!card.querySelector('.msg-body-text')?.textContent?.includes('E2E-END')
    })
  })
}

export interface Stability {
  stable: boolean
  /** ms after the window opened that the last change happened. */
  settledAt: number
  first: Record<string, number>
  last: Record<string, number>
}

/** Sample the document, the panes and every message frame until their
 *  heights have not changed for ``quiet`` ms. They must settle within
 *  ``within`` ms: growth that never stops is the "scrolls forever" bug. */
export async function measureStability(page: Page, within = 2000, quiet = 500): Promise<Stability> {
  return page.evaluate(async ({ within, quiet, panes }) => {
    const sample = () => {
      const out: Record<string, number> = {
        'document.scrollHeight': document.documentElement.scrollHeight,
      }
      for (const sel of panes) {
        const el = document.querySelector(sel)
        if (el) out[`${sel}.scrollHeight`] = el.scrollHeight
      }
      document.querySelectorAll<HTMLIFrameElement>('.msg-body iframe').forEach((f, i) => {
        out[`message frame ${i + 1} height`] = f.offsetHeight
      })
      return out
    }
    const first = sample()
    let last = first
    let key = JSON.stringify(first)
    let changedAt = 0
    const t0 = performance.now()
    for (;;) {
      await new Promise(r => setTimeout(r, 50))
      const now = performance.now() - t0
      const s = sample()
      const k = JSON.stringify(s)
      if (k !== key) { key = k; last = s; changedAt = now }
      if (changedAt > within) return { stable: false, settledAt: Math.round(changedAt), first, last }
      if (now - changedAt >= quiet) return { stable: true, settledAt: Math.round(changedAt), first, last }
    }
  }, { within, quiet, panes: PANES })
}

/** Soft: the checks after it still run, so one report lists every broken
 *  invariant of a message. */
export async function expectStableLayout(page: Page, within = 2000, quiet = 500): Promise<void> {
  const s = await measureStability(page, within, quiet)
  const grew = Object.keys(s.last).filter(k => s.last[k] !== s.first[k])
    .map(k => `${k}: ${s.first[k].toLocaleString('en-US')} → ${s.last[k].toLocaleString('en-US')} px`)
  expect.soft(s.stable, `scroll heights still changing ${within} ms after the message opened ` +
                        `(unbounded growth):\n  ${grew.join('\n  ')}`).toBe(true)
}

/** The app shell fits the viewport: nothing makes the document or a pane
 *  wider than the window, and the document itself does not scroll (the
 *  panes do). */
export async function shellOverflow(page: Page): Promise<string[]> {
  return page.evaluate(({ shell }) => {
    const problems: string[] = []
    const root = document.documentElement
    const vw = root.clientWidth
    if (root.scrollWidth > vw + 1) problems.push(`document is ${root.scrollWidth}px wide in a ${vw}px viewport`)
    if (root.scrollHeight > root.clientHeight + 1) {
      problems.push(`the document scrolls: ${root.scrollHeight}px tall in a ${root.clientHeight}px viewport`)
    }
    for (const sel of shell) {
      document.querySelectorAll<HTMLElement>(sel).forEach((el, i) => {
        if (el.scrollWidth > el.clientWidth + 1) {
          problems.push(`${sel}${i ? `[${i}]` : ''} overflows sideways: content ${el.scrollWidth}px in ${el.clientWidth}px`)
        }
        const r = el.getBoundingClientRect()
        if (r.width && r.right > vw + 1) problems.push(`${sel}${i ? `[${i}]` : ''} ends at ${Math.round(r.right)}px, past the ${vw}px viewport`)
      })
    }
    return problems
  }, { shell: SHELL })
}

export interface FrameReport {
  problems: string[]
  /** Inline images that loaded, over all message frames. */
  imagesLoaded: number
}

/** Every expanded message is shown whole: its frame is as tall as its
 *  document (no inner scrollbar, nothing cut off), no ancestor clips it, and
 *  its end marker is inside it. Sideways scrolling inside a frame is allowed
 *  only for content that is wider than any screen (``wide``), and then it
 *  must be reachable. Text bodies wrap. */
export async function messageProblems(page: Page, wide: boolean): Promise<FrameReport> {
  return page.evaluate(({ wide }) => {
    const problems: string[] = []
    let imagesLoaded = 0
    const pane = document.querySelector('main.thread-list-container')
    document.querySelectorAll<HTMLElement>('.msg-expanded').forEach((card, n) => {
      const name = `message ${n + 1}`
      const frame = card.querySelector<HTMLIFrameElement>('.msg-body iframe')
      if (!frame) {
        const text = card.querySelector<HTMLElement>('.msg-body-text')
        if (!text) { problems.push(`${name}: no body`); return }
        if (text.scrollWidth > text.clientWidth + 1) {
          problems.push(`${name}: text body ${text.scrollWidth}px wide in ${text.clientWidth}px (long lines do not wrap)`)
        }
        return
      }
      const doc = frame.contentDocument
      if (!doc) { problems.push(`${name}: frame has no document`); return }
      const de = doc.documentElement
      const fh = frame.clientHeight
      if (de.scrollHeight > fh + 1) {
        problems.push(`${name}: document ${de.scrollHeight}px tall in a ${fh}px frame (cut off or inner scrollbar)`)
      }
      if (de.scrollWidth > de.clientWidth + 1) {
        if (!wide) problems.push(`${name}: content ${de.scrollWidth}px wide in a ${de.clientWidth}px frame (sideways scrollbar)`)
        const hidden = [de, doc.body].filter(el => el && getComputedStyle(el).overflowX !== 'visible' &&
                                                   getComputedStyle(el).overflowX !== 'auto' &&
                                                   getComputedStyle(el).overflowX !== 'scroll')
        if (hidden.length) problems.push(`${name}: wide content cannot be scrolled to (overflow-x hidden)`)
      }
      const end = doc.getElementById('e2e-end')
      if (!end) problems.push(`${name}: end marker missing`)
      else {
        const r = end.getBoundingClientRect()
        if (!r.height) problems.push(`${name}: end marker not rendered`)
        else if (r.bottom > fh + 1) problems.push(`${name}: end marker at ${Math.round(r.bottom)}px, below the ${fh}px frame`)
      }
      for (let el = frame.parentElement; el && el !== pane; el = el.parentElement) {
        const cs = getComputedStyle(el)
        if (cs.overflowY !== 'visible' && el.scrollHeight > el.clientHeight + 1 &&
            !['auto', 'scroll'].includes(cs.overflowY)) {
          problems.push(`${name}: clipped by ${el.className || el.tagName} (${el.clientHeight}px of ${el.scrollHeight}px)`)
        }
      }
      imagesLoaded += [...doc.images].filter(img => img.naturalWidth > 0).length
    })
    return { problems, imagesLoaded }
  }, { wide })
}

/** The end of every expanded message can be scrolled into view. */
export async function expectEndsReachable(page: Page): Promise<void> {
  const cards = page.locator('.msg-expanded')
  const n = await cards.count()
  for (let i = 0; i < n; i++) {
    const card = cards.nth(i)
    const end: Locator = await card.locator('.msg-body iframe').count()
      ? card.locator('.msg-body iframe').contentFrame().locator('#e2e-end')
      : card.locator('.msg-body-text').getByText(/E2E-END/)
    // scrollIntoView() from inside the frame scrolls the panes around it too.
    // Not scrollIntoViewIfNeeded(): it waits for the element to stop moving.
    await end.evaluate(el => el.scrollIntoView({ block: 'center' }))
    await expect.soft(end, `the end of message ${i + 1} is reachable`).toBeInViewport({ timeout: 3000 })
  }
}

/** Text in the open messages whose contrast with what is painted behind it
 *  is below ``min``:1 (WCAG's ratio). Behind a message's text is the nearest
 *  opaque background in its frame, else the frame's canvas: dark when the
 *  message declares a dark colour scheme and the browser prefers dark (Chrome
 *  then paints an opaque backdrop), else the iframe element's own background. */
export async function lowContrastText(page: Page, min = 3): Promise<string[]> {
  return page.evaluate(min => {
    type RGBA = { r: number; g: number; b: number; a: number }
    const parse = (c: string): RGBA | null => {
      const m = c.match(/rgba?\(([^)]+)\)/)
      if (!m) return null
      const [r, g, b, a = 1] = m[1].split(/[\s,/]+/).filter(Boolean).map(Number)
      return { r, g, b, a }
    }
    const lum = ({ r, g, b }: RGBA) => {
      const f = (v: number) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4 }
      return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)
    }
    const ratio = (x: RGBA, y: RGBA) => {
      const [hi, lo] = [lum(x), lum(y)].sort((p, q) => q - p)
      return (hi + 0.05) / (lo + 0.05)
    }
    const css = (c: RGBA) => `rgb(${c.r}, ${c.g}, ${c.b})`
    const problems: string[] = []
    const check = (root: Element, name: string, canvas: () => RGBA) => {
      const walker = root.ownerDocument.createTreeWalker(root, NodeFilter.SHOW_TEXT)
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        const text = node.textContent?.trim()
        const el = node.parentElement
        if (!text || !el || !el.getClientRects().length) continue
        const view = el.ownerDocument.defaultView!
        if (view.getComputedStyle(el).visibility === 'hidden') continue
        const color = parse(view.getComputedStyle(el).color)
        let bg: RGBA | null = null
        for (let e: Element | null = el; e && !bg; e = e.parentElement) {
          const c = parse(view.getComputedStyle(e).backgroundColor)
          if (c && c.a > 0.5) bg = c
        }
        bg ??= canvas()
        if (color && ratio(color, bg) < min) {
          problems.push(`${name}: "${text.slice(0, 40)}" is ${css(color)} on ${css(bg)} ` +
                        `(${ratio(color, bg).toFixed(2)}:1)`)
        }
        if (problems.length > 8) return
      }
    }
    document.querySelectorAll('.msg-expanded').forEach((card, n) => {
      const frame = card.querySelector<HTMLIFrameElement>('.msg-body iframe')
      const doc = frame?.contentDocument
      if (frame && doc?.body) {
        const view = doc.defaultView!
        const scheme = view.getComputedStyle(doc.documentElement).colorScheme
        const canvas = () => scheme.includes('dark') && view.matchMedia('(prefers-color-scheme: dark)').matches
          ? { r: 18, g: 18, b: 18, a: 1 }
          : parse(getComputedStyle(frame).backgroundColor) ?? { r: 255, g: 255, b: 255, a: 1 }
        check(doc.body, `message ${n + 1}`, canvas)
      } else {
        const text = card.querySelector('.msg-body-text')
        if (text) check(text, `message ${n + 1}`, () => parse(getComputedStyle(document.body).backgroundColor)!)
      }
    })
    return problems
  }, min)
}
