/** Getting around the mailbox: Gmail-style keys, the browser's Back and
 *  Forward between views and in and out of a conversation, a reload, the
 *  phone's drawer, and the label picker opened and closed. On the 200-message
 *  account; nothing here changes mail (opening a message marks it read, as in
 *  list.spec.ts). */
import type { Page } from '@playwright/test'
import { storageFor } from '../lib/env'
import { expect, openMailbox, row, test } from '../lib/test'

test.use({ storageState: storageFor('bulk') })

const rows = (page: Page) => page.locator('li.thread-row')
const subjectOf = async (page: Page, i: number) =>
  (await rows(page).nth(i).locator('.thread-subject').textContent())!.trim()
const opened = (page: Page) => page.locator('.tv-subject h2')
const position = (page: Page) => page.locator('.thread-nav-info')
const pane = (page: Page) => page.locator('main.thread-list-container')

/** The page size in use (a flows test changes it), from "1–50 of 200". */
async function pageSize(page: Page): Promise<number> {
  const info = page.locator('.page-info')
  await expect(info).toHaveText(/^1–(25|50|100) of 200$/)
  return Number((await info.textContent())!.match(/–(\d+)/)![1])
}

/** A sidebar entry; the less used ones are behind "More". */
async function pick(page: Page, view: string) {
  const nav = page.locator('nav.sidebar')
  const button = nav.getByRole('button', { name: new RegExp(`^${view}\\b`) })
  if (!await button.isVisible()) await nav.getByRole('button', { name: 'More', exact: true }).click()
  await button.click()
}

test.describe('desktop', () => {
  test.beforeEach(async ({ page, accounts }, testInfo) => {
    test.skip(testInfo.project.name !== 'desktop', 'keyboard and history; the phone has its own test')
    await openMailbox(page, accounts.bulk)
    await pageSize(page)
  })

  test('keys move, select, open, step through and close', async ({ page }) => {
    await expect(rows(page).nth(0)).toHaveClass(/\bselected\b/)
    await page.keyboard.press('j')
    await expect(rows(page).nth(1)).toHaveClass(/\bselected\b/)
    await expect(rows(page).nth(0)).not.toHaveClass(/\bselected\b/)
    await page.keyboard.press('k')
    await expect(rows(page).nth(0)).toHaveClass(/\bselected\b/)

    // x checks the cursor row and shows what can be done to it; x again clears it.
    await page.keyboard.press('x')
    await expect(rows(page).nth(0)).toHaveClass(/\bchecked\b/)
    await expect(page.locator('.selection-count')).toHaveText('1 selected')
    await page.keyboard.press('x')
    await expect(rows(page).nth(0)).not.toHaveClass(/\bchecked\b/)
    await expect(page.locator('.selection-count')).toHaveCount(0)

    // o opens the cursor row; j and k step through the list; u goes back to it.
    const second = await subjectOf(page, 1)
    const third = await subjectOf(page, 2)
    await page.keyboard.press('j')
    await page.keyboard.press('o')
    await expect(opened(page)).toHaveText(second)
    await expect(position(page)).toHaveText('2 of 200')
    await page.keyboard.press('j')
    await expect(opened(page)).toHaveText(third)
    await expect(position(page)).toHaveText('3 of 200')
    await page.keyboard.press('k')
    await expect(opened(page)).toHaveText(second)
    await page.keyboard.press('u')
    await expect(opened(page)).toHaveCount(0)
    // The cursor stays on the conversation that was open.
    await expect(rows(page).nth(1)).toHaveClass(/\bselected\b/)

    // Escape closes a conversation too.
    await page.keyboard.press('Enter')
    await expect(opened(page)).toHaveText(second)
    await page.keyboard.press('Escape')
    await expect(opened(page)).toHaveCount(0)
    await expect(rows(page).first()).toBeVisible()
  })

  test('? lists the keys, / goes to search, l opens the label picker', async ({ page }) => {
    await page.keyboard.press('?')
    const help = page.getByRole('dialog', { name: 'Keyboard shortcuts' })
    await expect(help).toBeVisible()
    // Keys meant for the mailbox do nothing while the list is open.
    await page.keyboard.press('j')
    await expect(rows(page).nth(0)).toHaveClass(/\bselected\b/)
    await page.keyboard.press('Escape')
    await expect(help).toHaveCount(0)

    await page.keyboard.press('/')
    await expect(page.getByRole('searchbox', { name: 'Search mail' })).toBeFocused()
    await page.getByRole('searchbox', { name: 'Search mail' }).blur()

    await page.keyboard.press('l')
    const picker = page.getByRole('dialog', { name: 'Labels' })
    await expect(picker).toBeVisible()
    await expect(picker.getByPlaceholder('Filter or create a label')).toBeFocused()
    // The picker has the keys while it is open: e does not archive behind it.
    await page.keyboard.press('e')
    await expect(page.locator('.undo-toast')).toHaveCount(0)
    await page.keyboard.press('Escape')
    await expect(picker).toHaveCount(0)

    // The toolbar's Labels button, for checked rows.
    await rows(page).nth(2).getByRole('checkbox').check()
    await page.locator('.thread-list-toolbar').getByTitle('Labels (l)').click()
    await expect(picker).toBeVisible()
    await picker.getByPlaceholder('Filter or create a label').press('Escape')
    await expect(picker).toHaveCount(0)
    await rows(page).nth(2).getByRole('checkbox').uncheck()
    await expect(page.locator('.selection-count')).toHaveCount(0)
  })

  test('Back and Forward between views and out of a conversation; a reload stays put', async ({ page }) => {
    const size = await pageSize(page)
    // Open a conversation from far down the list: Back returns to the same place.
    const target = Math.min(size, 50) - 5
    await rows(page).nth(target).scrollIntoViewIfNeeded()
    const top = await pane(page).evaluate(el => el.scrollTop)
    expect(top, 'the list scrolled').toBeGreaterThan(100)
    const subject = await subjectOf(page, target)
    await rows(page).nth(target).click()
    await expect(opened(page)).toHaveText(subject)
    await page.goBack()
    await expect(opened(page)).toHaveCount(0)
    await expect(rows(page).nth(target)).toBeVisible()
    await expect.poll(() => pane(page).evaluate(el => el.scrollTop)).toBe(top)

    // A search is a view of its own: Back returns to the Inbox, Forward to the search.
    const box = page.getByRole('searchbox', { name: 'Search mail' })
    await box.fill('"Bulk message 007"')
    await box.press('Enter')
    await expect(rows(page)).toHaveCount(1)
    await expect(row(page, 'Bulk message 007')).toBeVisible()
    await page.goBack()
    await expect(page.locator('.page-info')).toHaveText(new RegExp(`^1–${size} of 200$`))
    await expect(box).toHaveValue('')
    await page.goForward()
    await expect(rows(page)).toHaveCount(1)
    await expect(box).toHaveValue('"Bulk message 007"')

    // A reload stays in the view it was in.
    await page.reload()
    await expect(rows(page)).toHaveCount(1)
    await expect(row(page, 'Bulk message 007')).toBeVisible()
    await expect(box).toHaveValue('"Bulk message 007"')

    // A sidebar view, then Back to the search it was picked from.
    await pick(page, 'Starred')
    await expect(rows(page)).toHaveCount(18)
    await page.goBack()
    await expect(rows(page)).toHaveCount(1)
    await expect(box).toHaveValue('"Bulk message 007"')
  })
})

test('phone: the drawer opens, Back closes it, and a view picked in it is one Back away',
     async ({ page, accounts }, testInfo) => {
  test.skip(testInfo.project.name !== 'phone', 'the drawer is the phone layout')
  await openMailbox(page, accounts.bulk)
  const size = await pageSize(page)
  const menu = page.getByRole('button', { name: 'Mailboxes' })
  const nav = page.locator('nav.sidebar')

  await menu.click()
  await expect(menu).toHaveAttribute('aria-expanded', 'true')
  await expect(nav).toBeInViewport()
  // Back closes the drawer, and only that: the app is still on the Inbox.
  await page.goBack()
  await expect(menu).toHaveAttribute('aria-expanded', 'false')
  await expect(nav).not.toBeInViewport()
  await expect(page.locator('.page-info')).toHaveText(new RegExp(`^1–${size} of 200$`))

  // A view picked in the drawer closes it and takes its place in history.
  await menu.click()
  await pick(page, 'Starred')
  await expect(menu).toHaveAttribute('aria-expanded', 'false')
  await expect(rows(page)).toHaveCount(18)
  await page.goBack()
  await expect(page.locator('.page-info')).toHaveText(new RegExp(`^1–${size} of 200$`))
  await expect(menu).toHaveAttribute('aria-expanded', 'false')

  // Picking the view already showing just closes the drawer.
  await menu.click()
  await pick(page, 'Inbox')
  await expect(menu).toHaveAttribute('aria-expanded', 'false')
  await expect(page.locator('.page-info')).toHaveText(new RegExp(`^1–${size} of 200$`))
  // And Back from there would leave the app: no drawer or view entry is left over.
  expect(await page.evaluate(() => history.state?.drawer ?? false)).toBe(false)
})
