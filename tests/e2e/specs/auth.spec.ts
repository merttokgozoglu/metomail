/** Sign in and sign out, on a session of its own: signing out the shared
 *  one would sign every other test out with it. */
import { UI_PASSWORD } from '../lib/env'
import { knownBug } from '../lib/known-bugs'
import { expect, test } from '../lib/test'

test.use({
  storageState: { cookies: [], origins: [] },
  // The wrong password below is refused on purpose.
  allowedConsole: [/status of 401 .*\/api\/auth\/login$/],
})

test('sign in, sign out, and stay signed out', async ({ page }, testInfo) => {
  knownBug(testInfo, 'auth')
  await page.goto('/')
  await expect(page.getByText('Sign in to your mail')).toBeVisible()

  await test.step('a wrong password is refused', async () => {
    await page.getByPlaceholder('Password').fill('not-the-password')
    await page.getByRole('button', { name: 'Sign in' }).click()
    await expect(page.locator('.login-error')).toHaveText('Wrong password')
  })

  await test.step('the right one opens the mailbox', async () => {
    await page.getByPlaceholder('Password').fill(UI_PASSWORD)
    await page.getByRole('button', { name: 'Sign in' }).click()
    await expect(page.locator('.thread-row').first()).toBeVisible()
  })

  await test.step('sign out from Settings → Security', async () => {
    await page.getByTitle('Settings').click()
    const dialog = page.getByRole('dialog', { name: 'Settings' })
    await dialog.getByRole('tab', { name: 'Security' }).click()
    await dialog.getByRole('button', { name: 'Sign out' }).click()
    await expect(page.getByText('Sign in to your mail')).toBeVisible()
    await expect(page.locator('.thread-row')).toHaveCount(0)
  })

  await test.step('the session is gone on the server', async () => {
    await page.reload()
    await expect(page.getByText('Sign in to your mail')).toBeVisible()
    const status = await (await page.request.get('/api/auth/status')).json()
    expect(status.authenticated).toBe(false)
    expect((await page.request.get('/api/accounts')).status()).toBe(401)
  })
})
