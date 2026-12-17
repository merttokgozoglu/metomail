/** The suite's `test`: Playwright's, plus the accounts the setup project made
 *  and a console watcher that fails any test whose page logged an error. */
import { readFileSync } from 'node:fs'
import { test as base, expect, type ConsoleMessage, type Page } from '@playwright/test'
import { ACCOUNTS_FILE } from './env'

export interface SeededAccount {
  id: string
  email: string
  /** Messages the seeder put in the Inbox. */
  inbox: number
}
export type Accounts = Record<'corpus' | 'flows' | 'bulk', SeededAccount>

export function readAccounts(): Accounts {
  return JSON.parse(readFileSync(ACCOUNTS_FILE, 'utf8')) as Accounts
}

/** What the browser reports that is not a problem in the product: the
 *  message frame refusing remote images (its Content-Security-Policy: the
 *  "Remote images are hidden" privacy feature) and refusing scripts (its
 *  sandbox; Playwright's own trace recorder trips it too). */
function expected(msg: ConsoleMessage): boolean {
  const text = msg.text()
  return (/(Refused to load|Loading) the image 'https?:/.test(text) && /Content Security Policy/.test(text)) ||
    /^Blocked script execution in '(about:blank|blob:[^']+)' because the document's frame is sandboxed and the 'allow-scripts' permission is not set\.$/.test(text)
}

interface Fixtures {
  accounts: Accounts
  /** Console errors and uncaught exceptions seen so far in this test. */
  consoleProblems: string[]
  /** Console errors a test provokes on purpose, matched against
   *  "<message> <url>" (e.g. the 403 of a wrong password). */
  allowedConsole: RegExp[]
}

export const test = base.extend<Fixtures>({
  allowedConsole: [[], { option: true }],
  accounts: async ({}, use) => { await use(readAccounts()) },
  consoleProblems: [async ({ page, allowedConsole }, use, testInfo) => {
    const problems: string[] = []
    page.on('console', msg => {
      if (msg.type() !== 'error' || expected(msg)) return
      const where = msg.location().url
      if (allowedConsole.some(re => re.test(`${msg.text()} ${where}`))) return
      problems.push(`console.error: ${msg.text()}${where ? ` (${where.slice(0, 120)})` : ''}`)
    })
    page.on('pageerror', err => problems.push(`uncaught: ${err.message}`))
    await use(problems)
    if (problems.length) {
      await testInfo.attach('console-problems.txt', { body: problems.join('\n'), contentType: 'text/plain' })
    }
    expect(problems, 'no console errors or uncaught exceptions').toEqual([])
  }, { auto: true }],
})

export { expect }

/** Open the mailbox and wait for its first page of conversations. Which
 *  account is current comes with the storage state (`storageFor`). */
export async function openMailbox(page: Page, account: SeededAccount): Promise<void> {
  await page.goto('/')
  expect(await page.evaluate(() => localStorage.getItem('metomail-account')),
         `the storage state makes ${account.email} current`).toBe(account.id)
  await expect(page.locator('.thread-row').first()).toBeVisible()
}

/** The list row whose text contains ``text``. */
export function row(page: Page, text: string | RegExp) {
  return page.locator('li.thread-row').filter({ hasText: text })
}
