// Reading-pane check against a running metomail: open each conversation on the
// first page of the Inbox and fail if the page keeps growing, or a message
// frame scrolls inside itself or is taller than its message.
//
//   node tests/browser/reading-pane-height.mjs http://127.0.0.1:19700 [--phone]
//
// Needs Google Chrome and playwright-core in node_modules or on NODE_PATH.
// Seed HTML mail first (scripts/demo-seed, or your own); plain-text mail has
// no frame to check.
import { createRequire } from 'node:module'

const { chromium } = createRequire(import.meta.url)('playwright-core')  // honours NODE_PATH

const base = process.argv[2] || 'http://127.0.0.1:19700'
const phone = process.argv.includes('--phone')
// Classic scrollbars, as on Windows and Linux: Playwright hides them by default.
const browser = await chromium.launch({ channel: 'chrome', headless: true, ignoreDefaultArgs: ['--hide-scrollbars'] })
const page = await browser.newPage({ viewport: phone ? { width: 390, height: 844 } : { width: 1400, height: 900 } })
await page.goto(base)
await page.waitForSelector('.thread-row', { timeout: 20000 })
const count = await page.locator('.thread-row').count()
const failures = []

for (let i = 0; i < count; i++) {
  await page.locator('.thread-row').nth(i).click()
  await page.waitForSelector('.thread-detail')
  await page.waitForTimeout(1000)
  const height = () => page.evaluate(() => document.querySelector('.thread-detail').scrollHeight)
  const start = await height()
  await page.waitForTimeout(1500)
  const grown = (await height()) - start
  const frames = await page.evaluate(() => [...document.querySelectorAll('.msg-body iframe')].map(f => {
    const root = f.contentDocument.documentElement
    const scroller = f.contentDocument.scrollingElement || root
    scroller.scrollTop = 50
    const inner = scroller.scrollTop
    scroller.scrollTop = 0
    // Content height at the frame's size (plus a horizontal scrollbar), against the frame.
    const bar = f.contentWindow.innerHeight - root.clientHeight
    return { frame: f.getBoundingClientRect().height, content: root.scrollHeight + bar, inner }
  }))
  const subject = await page.locator('.tv-subject h2').textContent()
  if (grown > 0) failures.push(`${subject}: the page grew ${grown}px in 1.5 s`)
  frames.forEach((f, n) => {
    if (f.inner > 0) failures.push(`${subject}: message ${n + 1} scrolls inside its frame`)
    if (f.frame > f.content + 2) failures.push(`${subject}: message ${n + 1} frame ${f.frame}px for ${f.content}px`)
  })
  await page.click('.tv-toolbar button[title^="Back"]')
  await page.waitForSelector('.thread-row')
}
await browser.close()
console.log(failures.length ? failures.join('\n') : `${count} conversations: ok`)
process.exit(failures.length ? 1 : 0)
