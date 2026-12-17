/** Open every message of the corpus, at phone and desktop width, and check
 *  the layout invariants on each. */
import { CORPUS, DARK } from '../lib/corpus'
import { storageFor } from '../lib/env'
import { INTERMITTENT, knownBug } from '../lib/known-bugs'
import { expandAll, expectEndsReachable, expectStableLayout, lowContrastText, messageProblems,
         shellOverflow, waitForBodies } from '../lib/layout'
import { expect, openMailbox, row, test } from '../lib/test'

test.use({ storageState: storageFor('corpus') })

for (const c of CORPUS) {
  test(`${c.id}: ${c.what}`, async ({ page, accounts }, testInfo) => {
    knownBug(testInfo, c.id)
    await openMailbox(page, accounts.corpus)
    await row(page, `[${c.id}]`).click()
    await expect(page.locator('.tv-subject h2')).toContainText(`[${c.id}]`)
    await expandAll(page)
    await expect(page.locator('.msg-expanded')).toHaveCount(c.messages ?? 1)
    await waitForBodies(page)

    await test.step('scroll heights settle within 2 s', () => expectStableLayout(page))

    await test.step('no sideways overflow of the app shell', async () => {
      expect.soft(await shellOverflow(page)).toEqual([])
    })

    await test.step('the whole message shows, without an inner scrollbar', async () => {
      const report = await messageProblems(page, !!c.wide)
      expect.soft(report.problems).toEqual([])
      expect.soft(report.imagesLoaded, 'inline images loaded').toBeGreaterThanOrEqual(c.images ?? 0)
      await expectEndsReachable(page)
    })

    if (c.remote) await expect.soft(page.getByText('Remote images are hidden')).toBeVisible()
    if (c.attachments) {
      const chips = page.locator('.attachment-chip')
      const bug = INTERMITTENT['attachments-first-open']
      if (bug && !await expect(chips).toHaveCount(c.attachments, { timeout: 3000 }).then(() => true, () => false)) {
        testInfo.annotations.push({ type: 'intermittent', description: bug })
        await page.reload()
        await row(page, `[${c.id}]`).click()
      }
      await expect.soft(chips).toHaveCount(c.attachments)
    }
    if (c.text) {
      const frame = page.locator('.msg-expanded .msg-body iframe')
      const where = await frame.count() ? frame.contentFrame().locator('body') : page.locator('.msg-body-text')
      await expect.soft(where).toContainText(c.text)
    }
  })
}

test.describe('dark theme', () => {
  // The app follows the system theme ("auto"), and so do messages that
  // bring their own dark-mode CSS.
  test.use({ colorScheme: 'dark' })

  for (const id of DARK) {
    test(`${id}: text stays readable`, async ({ page, accounts }, testInfo) => {
      test.skip(testInfo.project.name !== 'desktop', 'colours do not depend on the width')
      knownBug(testInfo, `dark:${id}`)
      await openMailbox(page, accounts.corpus)
      await row(page, `[${id}]`).click()
      await expandAll(page)
      await waitForBodies(page)
      expect(await lowContrastText(page)).toEqual([])
    })
  }
})
