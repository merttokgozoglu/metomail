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
