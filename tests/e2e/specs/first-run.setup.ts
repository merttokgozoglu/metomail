/** First run, as a new user meets it: the setup code, a password, the first
 *  account through the form. Then the corpus and bulk accounts through the
 *  API, and the first sync of all three. Every other project depends on this. */
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { ACCOUNTS_FILE, IMAP_HOST, IMAP_PORT, MAIL_PASSWORD, SMTP_HOST, SMTP_PORT, STATE_DIR,
         STORAGE_STATE, storageFor, UI_PASSWORD, user } from '../lib/env'
import { api, count, seedMailboxes, setupCode, waitForSync } from '../lib/stack'
import { expect, test, type Accounts } from '../lib/test'

// The wrong setup code below is refused on purpose.
test.use({ allowedConsole: [/status of 403 .*\/api\/auth\/setup$/] })

test('first-run setup, sign-in and first account', async ({ page, request }) => {
  test.setTimeout(180_000)
  const seeded = await test.step('seed the test mailboxes over IMAP', () => seedMailboxes())

  await page.goto('/')
  const status = await (await request.get('/api/auth/status')).json()
  expect(status.auth_required, 'the suite runs with authentication on').toBe(true)

  if (status.setup_required) {
    await test.step('choose the password with the setup code', async () => {
      await expect(page.getByText('Choose the password that protects this mailbox')).toBeVisible()
      // A wrong code is refused and says where the right one is.
      await page.getByLabel('Setup code').fill('not-the-code-0000')
      await page.getByPlaceholder('New password').fill(UI_PASSWORD)
      await page.getByPlaceholder('Repeat password').fill(UI_PASSWORD)
      await page.getByRole('button', { name: 'Continue' }).click()
      await expect(page.locator('.login-error')).toContainText('Wrong setup code')

      await page.getByLabel('Setup code').fill(setupCode())
      await page.getByRole('button', { name: 'Continue' }).click()
    })
  } else {
    // A stack that was set up by an earlier run (./run --keep): sign in.
    await test.step('sign in', async () => {
      await page.getByPlaceholder('Password').fill(UI_PASSWORD)
      await page.getByRole('button', { name: 'Sign in' }).click()
    })
  }

  // Signed in: the first-account form, or the mailbox of a kept stack.
  await expect(page.locator('.onboarding-card, header.header').first()).toBeVisible()
  const client = await api(page.request)
  const existing = (await client.get('/api/accounts')).accounts as { id: string }[]
  if (existing.length) {
    // Same reason: start from no accounts, so the first-account form shows.
    for (const a of existing) await client.delete(`/api/accounts/${a.id}`)
    await page.reload()
  }

  await test.step('add the first account through the form', async () => {
    await expect(page.getByRole('heading', { name: 'Add your first account' })).toBeVisible()
    await page.getByLabel('Email address').fill(user('flows'))
    await page.getByRole('button', { name: 'Continue' }).click()
    await expect(page.getByText('Your mail server')).toBeVisible()
    await page.getByLabel('Your name').fill('E2E Flows')
    await page.getByLabel('Password', { exact: true }).fill(MAIL_PASSWORD)
    // metomail.test is no known provider, so the server settings are open.
    const imap = page.getByRole('group', { name: 'Incoming (IMAP)' })
    await imap.getByRole('combobox').selectOption('none')
    await imap.getByLabel('Server', { exact: true }).fill(IMAP_HOST)
    await imap.getByLabel('Port', { exact: true }).fill(String(IMAP_PORT))
    await imap.getByLabel('User name', { exact: true }).fill(user('flows'))
    await expect(page.getByLabel('Send mail from this account (SMTP)')).toBeChecked()
    const smtp = page.getByRole('group', { name: 'Outgoing (SMTP)' })
    await smtp.getByRole('combobox').selectOption('none')
    await smtp.getByLabel('Server', { exact: true }).fill(SMTP_HOST)
    await smtp.getByLabel('Port', { exact: true }).fill(String(SMTP_PORT))
    await smtp.getByLabel('User name', { exact: true }).fill(user('flows'))
    await page.getByRole('button', { name: 'Connect' }).click()
    // The mailbox replaces the form; mail arrives with the first sync.
    await expect(page.locator('.thread-row', { hasText: 'Flow: open me' })).toBeVisible({ timeout: 60_000 })
  })

  mkdirSync(STATE_DIR, { recursive: true })
  await page.context().storageState({ path: STORAGE_STATE })

  const accounts = await test.step('add the corpus and bulk accounts through the API', async () => {
    const out: Partial<Accounts> = {}
    for (const name of ['corpus', 'bulk'] as const) {
      const created = await client.post('/api/accounts', {
        email: user(name), name: `E2E ${name}`, password: MAIL_PASSWORD,
        imap: { host: IMAP_HOST, port: IMAP_PORT, security: 'none', username: user(name) },
        smtp: null,
      })
      out[name] = { id: created.id, email: user(name), inbox: seeded[name].inbox }
    }
    const all = (await client.get('/api/accounts')).accounts as { id: string; email: string }[]
    const flows = all.find(a => a.email === user('flows'))
    expect(flows, 'the account added through the form exists').toBeTruthy()
    out.flows = { id: flows!.id, email: user('flows'), inbox: seeded.flows.inbox }
    return out as Accounts
  })

  await test.step('wait for the first sync of every account', async () => {
    await waitForSync(client, Object.values(accounts).map(a => a.id))
    for (const a of Object.values(accounts)) {
      await expect.poll(() => count(client, a.id, 'tag:inbox', false), { message: `${a.email} Inbox` })
        .toBe(a.inbox)
    }
  })

  writeFileSync(ACCOUNTS_FILE, JSON.stringify(accounts, null, 2))
  // One signed-in state per account, each with that account current.
  const state = JSON.parse(readFileSync(STORAGE_STATE, 'utf8'))
  for (const [name, a] of Object.entries(accounts)) {
    for (const origin of state.origins) {
      origin.localStorage = origin.localStorage.filter((e: { name: string }) => e.name !== 'metomail-account')
      origin.localStorage.push({ name: 'metomail-account', value: a.id })
    }
    writeFileSync(storageFor(name), JSON.stringify(state, null, 2))
  }
})
