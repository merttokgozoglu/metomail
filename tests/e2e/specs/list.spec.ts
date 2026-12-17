/** The thread list with 200 conversations: long subjects and senders,
 *  paging, scrolling, and opening messages from it, at phone and desktop width. */
import { storageFor } from '../lib/env'
import { knownBug } from '../lib/known-bugs'
import { expectStableLayout, messageProblems, shellOverflow, waitForBodies } from '../lib/layout'
import { expect, openMailbox, row, test } from '../lib/test'

test.use({ storageState: storageFor('bulk') })

test('200-message list pages, scrolls and stays inside the window', async ({ page, accounts }, testInfo) => {
  knownBug(testInfo, 'list')
  await openMailbox(page, accounts.bulk)
  const rows = page.locator('li.thread-row')
  const info = page.locator('.page-info')
  // Whatever the page size is (a flows test changes it), the first page is full.
  await expect(info).toHaveText(/^1–(25|50|100) of 200$/)
  const size = Number((await info.textContent())!.match(/–(\d+)/)![1])
  await expect(rows).toHaveCount(size)

  await test.step('the list settles and fits the window', async () => {
    await expectStableLayout(page)
    expect.soft(await shellOverflow(page)).toEqual([])
  })

  await test.step('scrolling to the bottom does not grow the list', async () => {
    const pane = page.locator('main.thread-list-container')
    await pane.evaluate(el => { el.scrollTop = el.scrollHeight })
    await expectStableLayout(page)
    await expect(rows.last()).toBeInViewport()
    expect.soft(await shellOverflow(page)).toEqual([])
  })

  await test.step('page through to the oldest message', async () => {
    for (let from = size + 1; from <= 200; from += size) {
      await page.getByTitle('Older').click()
      await expect(info).toHaveText(`${from}–${Math.min(from + size - 1, 200)} of 200`)
    }
    await expect(page.getByTitle('Older')).toBeDisabled()
    await expect(row(page, 'Bulk message 200')).toBeVisible()
    expect.soft(await shellOverflow(page)).toEqual([])
  })

  await test.step('open the oldest message and step back with k', async () => {
    await row(page, 'Bulk message 200').click()
    await expect(page.locator('.tv-subject h2')).toHaveText(/Bulk message 200/)
    await expect(page.locator('.thread-nav-info')).toHaveText('200 of 200')
    await waitForBodies(page)
    await page.keyboard.press('k')
    await expect(page.locator('.tv-subject h2')).toHaveText(/Bulk message 199/)
    await waitForBodies(page)
    await expectStableLayout(page)
    expect.soft(await shellOverflow(page)).toEqual([])
    expect.soft((await messageProblems(page, false)).problems).toEqual([])
  })

  await test.step('a long subject wraps or truncates in the conversation view', async () => {
    await page.getByTitle('Back to list (u)').click()
    await row(page, 'Bulk message 175').click()
    await expect(page.locator('.tv-subject h2')).toContainText('goes on and on')
    await waitForBodies(page)
    expect.soft(await shellOverflow(page)).toEqual([])
  })
})
