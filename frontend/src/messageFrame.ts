/** Message HTML in the sandboxed reading-pane frame: the document around it,
 *  and fitting the frame to the message so the page, not the frame, scrolls. */

/** The document shown in the sandboxed frame.
 *
 * Remote content is blocked by a Content-Security-Policy inside the document,
 * so tracking pixels, CSS backgrounds and web fonts are stopped by the browser
 * itself rather than by rewriting markup. Scripts never run: the frame is
 * sandboxed without allow-scripts.
 *
 * The frame is as tall as the message, so heights taken from it would follow
 * it: `html` and `body` keep their content's height whatever the sender's CSS
 * says (Mailchimp-style `height:100%` chains then resolve to auto too). It
 * never scrolls vertically either: with classic scrollbars, a wide message's
 * horizontal bar brought out a vertical one, which narrowed the text, which
 * then really overflowed — both states held, and the frame kept the bar. */
export function frameDocument(html: string, remote: boolean): string {
  const img = remote ? "img-src data: blob: https: http:" : 'img-src data: blob:'
  const csp = `default-src 'none'; ${img}; style-src 'unsafe-inline'; font-src data:; media-src data:`
  return `<!DOCTYPE html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="${csp}">
<meta http-equiv="x-dns-prefetch-control" content="off">
<base target="_blank">
<style>
:root{color-scheme:light !important;overflow-y:hidden !important}
:root,:root body{height:auto !important;min-height:0 !important;max-height:none !important}
body{font-family:Roboto,Arial,sans-serif;font-size:14px;line-height:1.55;
color:#202124;margin:0;padding:4px 0 8px;overflow-wrap:anywhere}
img{max-width:100%;height:auto}a{color:#1a73e8}pre{white-space:pre-wrap}
blockquote{border-left:3px solid #ddd;margin:8px 0;padding-left:12px;color:#5f6368}
</style></head><body>${html}</body></html>`
}

export interface FrameViewport {
  /** What 100vh means in the message: the window's height, not the frame's. */
  height: number
  width: number
  /** The browser prefers dark. The frame is always light, so the sender's
   *  dark-mode rules must not apply (light text on the white frame). */
  dark: boolean
}

// A number with a viewport-height unit (vh, dvh, svh, lvh, vb…, vmin, vmax),
// not part of a name such as `.h-100vh`.
const VIEWPORT_UNIT = /(?<![\w#.-])(-?)(\d*\.?\d+)([dsl]?v(?:h|b|min|max))\b/gi
const COLOR_SCHEME = /(prefers-color-scheme\s*:\s*)(dark|light)\b/gi
const FIXED = /position\s*:\s*fixed\b/gi
const RELEVANT = /v(?:h|b|min|max)\b|prefers-color-scheme|fixed/i

/** Sender CSS rewritten for a frame that is fitted to its content. */
export function rewriteCss(css: string, v: FrameViewport): string {
  let out = css.replace(VIEWPORT_UNIT, (_m, sign: string, n: string, unit: string) => {
    const u = unit.toLowerCase()
    const base = u.endsWith('min') ? Math.min(v.width, v.height)
      : u.endsWith('max') ? Math.max(v.width, v.height) : v.height
    return `${sign}${Math.round(parseFloat(n) * base) / 100}px`
  })
  // The frame never scrolls, so a pinned bar would only cover the message's
  // last lines (a fixed footer hid them); it stays where the sender put it.
  out = out.replace(FIXED, 'position:static')
  if (v.dark) {
    // Swapped, not removed: `not (prefers-color-scheme: dark)` keeps its meaning.
    out = out.replace(COLOR_SCHEME, (_m, p: string, s: string) =>
      p + (s.toLowerCase() === 'dark' ? 'light' : 'dark'))
  }
  return out
}

/** Make the parsed message safe to fit: links open without an opener, and
 *  CSS that would size itself to the frame, pin itself over the message or
 *  turn dark is rewritten. */
export function prepareFrame(doc: Document, v: FrameViewport): void {
  doc.querySelectorAll('a[href]').forEach(a => a.setAttribute('rel', 'noopener noreferrer'))
  const relevant = (s: string) => RELEVANT.test(s)
  doc.querySelectorAll('style').forEach(style => {
    const css = style.textContent ?? ''
    if (relevant(css)) style.textContent = rewriteCss(css, v)
  })
  doc.querySelectorAll('[style]').forEach(el => {
    const css = el.getAttribute('style') ?? ''
    if (relevant(css)) el.setAttribute('style', rewriteCss(css, v))
  })
  doc.querySelectorAll('[media]').forEach(el => {
    const media = el.getAttribute('media') ?? ''
    if (relevant(media)) el.setAttribute('media', rewriteCss(media, v))
  })
}

/** Narrower than this (a phone), a message laid out wider than the pane is
 *  scaled down to fit instead of being cut at the edge, as a 600px
 *  newsletter was; never below half size, past which it scrolls sideways. */
export const NARROW_PANE = 600
const MIN_SCALE = 0.5

/** Size the frame to the message.
 *
 * Measured with the frame collapsed: the root's scrollHeight is never less
 * than the frame itself, so fitting to it at the current size could only
 * grow, and whatever is sized to the frame (100vh, height:100%) grew with it
 * on every pass — the reading pane scrolled forever. The pane around the
 * frame is held at its height meanwhile, so the page does not jump, and the
 * message's overflow is hidden, so a scrollbar in the collapsed frame cannot
 * narrow the text it measures. */
export function fitFrame(iframe: HTMLIFrameElement, doc: Document): number {
  const box = iframe.parentElement
  const held = box?.style.minHeight ?? ''
  const root = doc.documentElement
  const overflow = root.style.overflow
  if (box) box.style.minHeight = `${box.offsetHeight}px`
  iframe.style.height = '0px'
  root.style.overflow = 'hidden'
  root.style.zoom = ''
  const width = root.clientWidth
  if (width > 0 && width < NARROW_PANE && root.scrollWidth > width) {
    let zoom = Math.max(width / root.scrollWidth, MIN_SCALE)
    root.style.zoom = String(zoom)
    // Text reflows at the new size; one more step takes in what it pushed out.
    if (zoom > MIN_SCALE && root.scrollWidth > width) {
      zoom = Math.max((zoom * width) / root.scrollWidth, MIN_SCALE)
      root.style.zoom = String(zoom)
    }
  }
  let height = root.scrollHeight
  root.style.overflow = overflow
  iframe.style.height = `${height}px`
  // A horizontal scrollbar (a wide table, where scrollbars take room) comes
  // out of the frame's height.
  const bar = (iframe.contentWindow?.innerHeight ?? 0) - root.clientHeight
  if (bar > 0 && bar < 40) {
    height += bar
    iframe.style.height = `${height}px`
  }
  if (box) box.style.minHeight = held
  return height
}
