// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { fitFrame, frameDocument, prepareFrame, rewriteCss } from './messageFrame'

/** A frame whose document lays out as `layout` says: jsdom has no layout,
 *  and what matters here is how the content answers the frame. */
interface Layout { scroll: number; client?: number; width?: number; scrollWidth?: number }
function fakeFrame(layout: (frame: number, root: { style: { overflow: string; zoom: string } }) => Layout) {
  const box = document.createElement('div')
  const iframe = document.createElement('iframe')
  box.appendChild(iframe)
  document.body.appendChild(box)
  const frame = () => parseFloat(iframe.style.height) || 0
  const root = {
    style: { overflow: '', zoom: '' },
    get scrollHeight() { return Math.max(frame(), layout(frame(), root).scroll) },
    get clientHeight() { return layout(frame(), root).client ?? frame() },
    get clientWidth() { return layout(frame(), root).width ?? 1000 },
    get scrollWidth() { return layout(frame(), root).scrollWidth ?? this.clientWidth },
  }
  Object.defineProperty(iframe, 'contentWindow', { value: { get innerHeight() { return frame() } } })
  return { box, iframe, root, doc: { documentElement: root } as unknown as Document }
}

describe('fitFrame', () => {
  it('does not grow when fitted again: the root is never shorter than the frame', () => {
    // An ordinary 500px message. The old fit (scrollHeight + 4 at the current
    // size) grew it by 4px on every pass, and a ResizeObserver on the frame
    // made the passes endless.
    const { iframe, doc } = fakeFrame(() => ({ scroll: 500 }))
    const heights = [1, 2, 3, 4, 5].map(() => fitFrame(iframe, doc))
    expect(heights).toEqual([500, 500, 500, 500, 500])
    expect(iframe.style.height).toBe('500px')
  })

  it('measures content sized to the frame (100vh, height:100%) at its natural height', () => {
    // min-height:100vh around 500px of content, plus 12px of padding.
    const { iframe, doc } = fakeFrame(frame => ({ scroll: Math.max(500, frame) + 12 }))
    iframe.style.height = '2000px'
    expect(fitFrame(iframe, doc)).toBe(512)
    expect(fitFrame(iframe, doc)).toBe(512)
  })

  it('shrinks when the message gets shorter, e.g. in a wider pane', () => {
    let natural = 900
    const { iframe, doc } = fakeFrame(() => ({ scroll: natural }))
    fitFrame(iframe, doc)
    natural = 400
    expect(fitFrame(iframe, doc)).toBe(400)
  })

  it('adds the height of a horizontal scrollbar', () => {
    const { iframe, doc } = fakeFrame(frame => ({ scroll: 300, client: frame - 15 }))
    expect(fitFrame(iframe, doc)).toBe(315)
  })

  it('holds the pane still while measuring and leaves it as it was', () => {
    const { box, iframe, doc } = fakeFrame(() => ({ scroll: 300 }))
    box.style.minHeight = '7px'
    fitFrame(iframe, doc)
    expect(box.style.minHeight).toBe('7px')
  })

  it('measures with the message overflow hidden, and gives it back', () => {
    const seen: string[] = []
    const { iframe, root, doc } = fakeFrame((frame, r) => {
      if (frame === 0) seen.push(r.style.overflow)
      return { scroll: 300 }
    })
    root.style.overflow = 'auto'
    fitFrame(iframe, doc)
    expect(seen.length).toBeGreaterThan(0)
    expect(new Set(seen)).toEqual(new Set(['hidden']))
    expect(root.style.overflow).toBe('auto')
  })

  it('scales a wide message down to a phone-sized pane, not below half', () => {
    const zoomed = (r: { style: { zoom: string } }, w: number) => w * (Number(r.style.zoom) || 1)
    const newsletter = fakeFrame((_, r) => ({ scroll: 300, width: 358, scrollWidth: zoomed(r, 600) }))
    fitFrame(newsletter.iframe, newsletter.doc)
    expect(Number(newsletter.root.style.zoom)).toBeCloseTo(358 / 600, 3)
    const statement = fakeFrame((_, r) => ({ scroll: 300, width: 358, scrollWidth: zoomed(r, 1400) }))
    fitFrame(statement.iframe, statement.doc)
    expect(statement.root.style.zoom).toBe('0.5')
    const desktop = fakeFrame((_, r) => ({ scroll: 300, width: 1112, scrollWidth: zoomed(r, 1400) }))
    fitFrame(desktop.iframe, desktop.doc)
    expect(desktop.root.style.zoom).toBe('')
  })

  it('takes in what the scaled text pushes out', () => {
    // A form 490px wide at full size that reflows 15px wider once scaled.
    const form = fakeFrame((_, r) => {
      const z = Number(r.style.zoom) || 1
      return { scroll: 300, width: 358, scrollWidth: z * (z < 1 ? 505 : 490) }
    })
    fitFrame(form.iframe, form.doc)
    expect(form.root.scrollWidth).toBeLessThanOrEqual(358.01)
  })
})

describe('rewriteCss', () => {
  const light = { height: 900, width: 1000, dark: false }
  const dark = { ...light, dark: true }

  it('reads viewport heights as shares of the window', () => {
    expect(rewriteCss('.w{min-height:100vh}', light)).toBe('.w{min-height:900px}')
    expect(rewriteCss('height: calc(100dvh - 20px)', light)).toBe('height: calc(900px - 20px)')
    expect(rewriteCss('height:50VH;width:10vmax;top:-.5vh', light))
      .toBe('height:450px;width:100px;top:-4.5px')
  })

  it('leaves names, widths and other units alone', () => {
    const css = '.h-100vh{width:100vw;height:20px} #x50vh{margin:1em}'
    expect(rewriteCss(css, light)).toBe(css)
  })

  it('keeps a fixed bar in the flow instead of over the last lines', () => {
    expect(rewriteCss('.bar{position: fixed;bottom:0}', light)).toBe('.bar{position:static;bottom:0}')
  })

  it('shows the light design when the browser prefers dark', () => {
    const css = '@media (prefers-color-scheme: dark){p{color:#fff}} ' +
                '@media not (prefers-color-scheme:light){h1{color:#eee}}'
    expect(rewriteCss(css, light)).toBe(css)
    expect(rewriteCss(css, dark)).toBe('@media (prefers-color-scheme: light){p{color:#fff}} ' +
                                       '@media not (prefers-color-scheme:dark){h1{color:#eee}}')
  })
})

describe('prepareFrame', () => {
  it('rewrites style sheets, style attributes and media attributes', () => {
    const doc = document.implementation.createHTMLDocument('m')
    doc.body.innerHTML =
      '<style>.a{height:100vh}</style><div style="min-height:50vh">x</div>' +
      '<picture><source media="(prefers-color-scheme: dark)" srcset="d.png"></picture>' +
      '<a href="https://example.com">l</a><p style="color:red">kept</p>'
    prepareFrame(doc, { height: 800, width: 600, dark: true })
    expect(doc.querySelector('style')!.textContent).toBe('.a{height:800px}')
    expect(doc.querySelector('div')!.getAttribute('style')).toBe('min-height:400px')
    expect(doc.querySelector('source')!.getAttribute('media')).toBe('(prefers-color-scheme: light)')
    expect(doc.querySelector('a')!.getAttribute('rel')).toBe('noopener noreferrer')
    expect(doc.querySelector('p')!.getAttribute('style')).toBe('color:red')
  })
})

describe('frameDocument', () => {
  it('keeps html and body at their content height, light, and scripts off by CSP', () => {
    const doc = frameDocument('<p>hi</p>', false)
    expect(doc).toContain(':root,:root body{height:auto !important;min-height:0 !important')
    expect(doc).toContain(':root{color-scheme:light !important;overflow-y:hidden !important}')
    expect(doc).toContain("default-src 'none'; img-src data: blob:;")
    expect(frameDocument('', true)).toContain('img-src data: blob: https: http:')
  })
})
