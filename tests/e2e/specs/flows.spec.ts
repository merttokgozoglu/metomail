/** The main flows on the account added through the form in first-run setup.
 *  They change mail and settings, so they run in order in one worker (the
 *  default for a file); a failure does not skip the ones after it. */
import { knownBug } from '../lib/known-bugs'
import { api, mailpitSearch } from '../lib/stack'
import { expect, openMailbox, row, test } from '../lib/test'
import { user } from '../lib/env'
import type { Page } from '@playwright/test'

/** A sidebar view; Archive, Spam and Trash are behind "More". */
function sidebar(page: Page, view: string) {
  const nav = page.locator('nav.sidebar')
  const button = nav.getByRole('button', { name: new RegExp(`^${view}\\b`) })
  return {
    async click() {
      if (!await button.isVisible()) await nav.getByRole('button', { name: 'More', exact: true }).click()
      await button.click()
    },
  }
}
const toast = (page: Page) => page.locator('.undo-toast')

test.beforeEach(async ({ page, accounts }, testInfo) => {
  knownBug(testInfo, testInfo.title)
  await openMailbox(page, accounts.flows)
})

test('inbox lists the seeded messages', async ({ page, accounts }) => {
  await expect(page.locator('.page-info')).toHaveText(`1–${accounts.flows.inbox} of ${accounts.flows.inbox}`)
  for (const subject of ['Flow: open me', 'Flow: archive me', 'Flow: trash me', 'Flow: star me']) {
    await expect(row(page, subject)).toBeVisible()
  }
  await expect(row(page, 'Flow: open me')).toHaveClass(/\bunread\b/)
})

test('open a conversation and go back', async ({ page }) => {
  await row(page, 'Flow: open me').click()
  await expect(page.locator('.tv-subject h2')).toHaveText('Flow: open me')
  await expect(page.locator('.msg-body-text')).toContainText('The quick brown fox opens this conversation.')
  await expect(page.locator('.msg-from').first()).toHaveText('Flow Sender')
  await page.getByTitle('Back to list (u)').click()
  await expect(row(page, 'Flow: open me')).toBeVisible()
  // Opening it marked it read.
  await expect(row(page, 'Flow: open me')).not.toHaveClass(/\bunread\b/)
})

test('archive from the conversation, then undo', async ({ page }) => {
  await row(page, 'Flow: archive me').click()
  await page.getByTitle('Archive (e)').click()
  await expect(toast(page)).toContainText('Archived: 1 message')
  // The next conversation opens (Gmail behaviour); back in the list it is gone.
  await page.getByTitle('Back to list (u)').click()
  await expect(row(page, 'Flow: archive me')).toHaveCount(0)
  await toast(page).getByRole('button', { name: 'Undo' }).click()
  await expect(row(page, 'Flow: archive me')).toBeVisible()
  // Back in the Inbox on the server too, not only on screen.
  await page.reload()
  await expect(row(page, 'Flow: archive me')).toBeVisible()
})

test('archive from the list lands in Archive', async ({ page }) => {
  await page.getByRole('checkbox', { name: 'Select Flow: filler one' }).check()
  await page.locator('.thread-list-toolbar').getByTitle('Archive (e)').click()
  await expect(toast(page)).toContainText('Archived: 1 message')
  await expect(row(page, 'Flow: filler one')).toHaveCount(0)
  await sidebar(page, 'Archive').click()
  await expect(row(page, 'Flow: filler one')).toBeVisible()
})

test('trash from the list', async ({ page }) => {
  await page.getByRole('checkbox', { name: 'Select Flow: trash me' }).check()
  await page.locator('.thread-list-toolbar').getByTitle('Delete (#)').click()
  await expect(toast(page)).toContainText('Moved to Trash: 1 message')
  await expect(row(page, 'Flow: trash me')).toHaveCount(0)
  await sidebar(page, 'Trash').click()
  await expect(row(page, 'Flow: trash me')).toBeVisible()
})

test('star and unstar', async ({ page }) => {
  const r = row(page, 'Flow: star me')
  await r.getByRole('button', { name: 'Star', exact: true }).click()
  await expect(r.getByRole('button', { name: 'Unstar' })).toBeVisible()
  await page.reload()
  await expect(row(page, 'Flow: star me').getByRole('button', { name: 'Unstar' })).toBeVisible()
  await sidebar(page, 'Starred').click()
  await expect(row(page, 'Flow: star me')).toBeVisible()
  await row(page, 'Flow: star me').getByRole('button', { name: 'Unstar' }).click()
  await expect(row(page, 'Flow: star me')).toHaveCount(0)
})

test('mark read and unread', async ({ page }) => {
  const r = () => row(page, 'Flow: read me')
  await expect(r()).toHaveClass(/\bunread\b/)
  await page.getByRole('checkbox', { name: 'Select Flow: read me' }).check()
  await page.locator('.thread-list-toolbar').getByTitle('Mark as read').click()
  await expect(r()).not.toHaveClass(/\bunread\b/)
  await page.reload()
  await expect(r()).not.toHaveClass(/\bunread\b/)
  await page.getByRole('checkbox', { name: 'Select Flow: read me' }).check()
  await page.locator('.thread-list-toolbar').getByTitle('Mark as unread').click()
  await expect(r()).toHaveClass(/\bunread\b/)
  await page.reload()
  await expect(r()).toHaveClass(/\bunread\b/)
})

test('search', async ({ page }) => {
  const box = page.getByRole('searchbox', { name: 'Search mail' })
  await box.fill('zebraquokka')
  await box.press('Enter')
  await expect(page.locator('li.thread-row')).toHaveCount(1)
  await expect(row(page, 'Flow: search target')).toBeVisible()
  await box.fill('subject:"filler two"')
  await box.press('Enter')
  await expect(page.locator('li.thread-row')).toHaveCount(1)
  await expect(row(page, 'Flow: filler two')).toBeVisible()
  await box.fill('nothingmatchesthis')
  await box.press('Enter')
  await expect(page.getByText('Nothing matches.')).toBeVisible()
})

test('search inside an attached document', async ({ page }) => {
  const box = page.getByRole('searchbox', { name: 'Search mail' })
  // Documents are read after the sync that brought them.
  await expect(async () => {
    await box.fill('narwhalfig')
    await box.press('Enter')
    await expect(row(page, 'Flow: with a document')).toBeVisible({ timeout: 2_000 })
  }).toPass({ timeout: 30_000 })
  await expect(page.locator('li.thread-row')).toHaveCount(1)
  const named = page.getByTitle('Found in Quarterly plan with a name that goes on and on.docx')
  await expect(named).toBeVisible()
  const [chip, list] = await Promise.all([named.boundingBox(), page.locator('li.thread-row').boundingBox()])
  expect(chip!.x + chip!.width).toBeLessThanOrEqual(list!.x + list!.width)
  // The icon is in the font: a missing one shows as its name, far wider.
  expect((await named.locator('.material-icons-outlined').boundingBox())!.width).toBeLessThan(20)
  const subject = page.locator('li.thread-row .thread-subject')
  for (const width of [1280, 1024, 820, 390]) {
    await page.setViewportSize({ width, height: 844 })
    await expect(named).toBeVisible()
    // Narrow, the sidebar slides away first.
    await expect(async () => expect(await page.locator('nav.sidebar').evaluate(e => e.getAnimations().length)).toBe(0)).toPass()
    const [chip, text, whole] = (await Promise.all([named, subject, page.locator('li.thread-row .thread-content')]
      .map(l => l.boundingBox()))).map(b => b!)
    // The name is cut short to leave room for the subject, and nothing sticks out.
    expect(chip.width, `name at ${width}`).toBeGreaterThan(47)
    expect(chip.x + chip.width, `name at ${width}`).toBeLessThanOrEqual(whole.x + whole.width + 1)
    expect(Math.min(text.x + text.width, whole.x + whole.width) - text.x, `subject at ${width}`).toBeGreaterThan(75)
    await page.screenshot({ path: `test-results/found-in-a-document-${width}.png` })
  }
})

test('a conversation opens at the message that has the document, between long ones', async ({ page }) => {
  // The first is unread, and has its height only once its frame has been parsed.
  await page.route(/\/threads\/[0-9a-f]{16}$/, async route => {
    const response = await route.fetch()
    const detail = await response.json()
    const long = (id: string, tags: string[]) => ({ ...detail.messages[0], id, tags, has_attachment: false,
                                                    body_html: '<p>A line of a long message.</p>'.repeat(150) })
    const messages = [long('before@e2e', ['unread']), detail.messages[0], long('after@e2e', [])]
    await route.fulfill({ response, json: { ...detail, messages } })
  })
  const box = page.getByRole('searchbox', { name: 'Search mail' })
  await expect(async () => {
    await box.fill('narwhalfig')
    await box.press('Enter')
    await expect(row(page, 'Flow: with a document')).toBeVisible({ timeout: 2_000 })
  }).toPass({ timeout: 30_000 })
  await row(page, 'Flow: with a document').click()
  const messages = page.locator('.messages-list > div')
  await expect(messages).toHaveCount(3)
  await expect.poll(async () => (await messages.first().boundingBox())!.height).toBeGreaterThan(2000)
  const top = async () => (await messages.nth(1).boundingBox())!.y
  await expect.poll(top).toBeLessThan(250)
  // From then on the page is the reader's.
  await page.mouse.move(700, 300)
  await page.mouse.wheel(0, -600)
  await expect.poll(top).toBeGreaterThan(400)
  await page.waitForTimeout(300)
  expect(await top()).toBeGreaterThan(400)
})

test('compose and send', async ({ page }) => {
  const subject = `E2E compose ${Date.now()}`
  await page.locator('nav.sidebar').getByTitle('Compose (c)').click()
  const dialog = page.getByRole('dialog', { name: 'New message' })
  await dialog.locator('#compose-to').fill(user('rcpt'))
  await dialog.locator('#compose-subject').fill(subject)
  await dialog.getByLabel('Message').fill('Hello from the browser suite.\nSecond line.')
  await dialog.getByRole('button', { name: 'Send' }).click()
  await expect(toast(page)).toContainText('Message sent')
  await expect(dialog).toHaveCount(0)

  // Delivered to the SMTP sink, to the right person.
  await expect.poll(() => mailpitSearch(subject).map(m => m.To.map(t => t.Address).join(',')))
    .toEqual([user('rcpt')])
  // And filed in Sent on the IMAP server (the send kicks a sync).
  await sidebar(page, 'Sent').click()
  await expect(async () => {
    await page.getByTitle('Refresh').click()
    await expect(row(page, subject)).toBeVisible({ timeout: 1000 })
  }).toPass({ timeout: 30_000 })
})

test('a settings change persists', async ({ page }) => {
  const client = await api(page.request)
  const before = (await client.get('/api/preferences')).page_size
  const next = before === 25 ? 50 : 25
  try {
    await page.getByTitle('Settings').click()
    const dialog = page.getByRole('dialog', { name: 'Settings' })
    await dialog.getByRole('tab', { name: 'General' }).click()
    const select = dialog.locator('.settings-pref-row', { hasText: 'Conversations per page' }).getByRole('combobox')
    await select.selectOption(String(next))
    await expect.poll(async () => (await client.get('/api/preferences')).page_size).toBe(next)
    await dialog.getByRole('button', { name: 'Close' }).click()
    await expect(dialog).toHaveCount(0)

    await page.reload()
    await page.getByTitle('Settings').click()
    await expect(page.getByRole('dialog', { name: 'Settings' }).locator('.settings-pref-row',
      { hasText: 'Conversations per page' }).getByRole('combobox')).toHaveValue(String(next))
  } finally {
    await client.post('/api/preferences', { page_size: before })
  }
})
