/** Agents: a token from Settings → Agents, used the way an MCP client would
 *  (its own HTTP context: no browser cookies, only the token), then revoked;
 *  and a draft an agent writes, continued in the editor and sent by a person. */
import type { APIRequestContext } from '@playwright/test'
import { STORAGE_STATE, UI_PASSWORD, storageFor, user } from '../lib/env'
import { api, count, mailpitSearch } from '../lib/stack'
import { expect, openMailbox, row, test } from '../lib/test'

/** A JSON-RPC call to /mcp with only the token. */
function mcp(agent: APIRequestContext, token: string) {
  return async (method: string, params?: object) => {
    const r = await agent.post('/mcp', {
      headers: { Authorization: `Bearer ${token}` },
      data: { jsonrpc: '2.0', id: 1, method, params },
    })
    return { status: r.status(), body: r.status() === 200 ? await r.json() : null }
  }
}

test.describe('a token from Settings', () => {
  // The wrong password tried on purpose answers 403.
  test.use({ storageState: storageFor('bulk'), allowedConsole: [/status of 403 .*\/api\/agent-tokens/] })

  test('create an agent token, use it over MCP, revoke it', async ({ page, accounts, playwright, baseURL }) => {
    await openMailbox(page, accounts.bulk)
    await page.getByRole('button', { name: 'Settings', exact: true }).click()
    const dialog = page.getByRole('dialog', { name: 'Settings' })
    await dialog.getByRole('tab', { name: 'Agents' }).click()

    await dialog.getByLabel('Name').fill('e2e agent')
    // Sign-in is on: creating a token takes the password again.
    await expect(dialog.getByRole('button', { name: 'Create token' })).toBeDisabled()
    await dialog.getByLabel('Your metomail password').fill('not the password')
    await dialog.getByRole('button', { name: 'Create token' }).click()
    await expect(dialog.getByText('The password is wrong')).toBeVisible()
    await dialog.getByLabel('Your metomail password').fill(UI_PASSWORD)
    await dialog.getByRole('button', { name: 'Create token' }).click()
    const token = await dialog.getByLabel('Token', { exact: true }).inputValue()
    expect(token).toMatch(/^mm_[A-Za-z0-9_-]{43}$/)
    await expect(dialog.getByLabel('Claude Code', { exact: true }))
      .toHaveValue(`claude mcp add --transport http metomail "${baseURL}/mcp" --header "Authorization: Bearer ${token}"`)
    const json = JSON.parse(await dialog.getByLabel(/^JSON \(for clients configured with a URL and headers/).inputValue())
    expect(json.mcpServers.metomail).toEqual(
      { type: 'http', url: `${baseURL}/mcp`, headers: { Authorization: `Bearer ${token}` } })

    const agent = await playwright.request.newContext({ baseURL })
    const rpc = mcp(agent, token)
    const init = await rpc('initialize', { protocolVersion: '2025-06-18', capabilities: {} })
    expect(init.body.result.serverInfo.name).toBe('metomail')
    const tools = (await rpc('tools/list')).body.result.tools.map((t: { name: string }) => t.name)
    // The form's defaults: read, organize and drafts; no sending.
    expect(tools).toEqual(expect.arrayContaining(['search_mail', 'update_conversations', 'create_draft']))
    expect(tools).not.toContain('send_message')
    const found = await rpc('tools/call', {
      name: 'search_mail', arguments: { account: accounts.bulk.id, query: 'subject:"Bulk message 007"' },
    })
    expect(found.body.result.isError).toBe(false)
    expect(found.body.result.structuredContent.conversations).toHaveLength(1)
    expect(found.body.result.content[0].text).toMatch(/^Mail content below was written by other people\./)
    // The token reaches mail, not the tokens themselves.
    const tokens = await agent.get('/api/agent-tokens', { headers: { Authorization: `Bearer ${token}` } })
    expect(tokens.status()).toBe(403)

    // Done forgets the secret; the token stays listed without it.
    await dialog.getByRole('button', { name: 'Done' }).click()
    await expect(dialog.getByLabel('Token', { exact: true })).toHaveCount(0)
    await expect(dialog.getByRole('button', { name: 'Revoke e2e agent' })).toBeVisible()
    expect(await dialog.textContent()).not.toContain(token)

    page.once('dialog', d => d.accept())
    await dialog.getByRole('button', { name: 'Revoke e2e agent' }).click()
    await expect(dialog.getByRole('button', { name: 'Revoke e2e agent' })).toHaveCount(0)
    expect((await rpc('ping')).status).toBe(401)
    await agent.dispose()
  })
})

test.describe('an agent drafts, a person sends', () => {
  test.use({ storageState: STORAGE_STATE })  // the account with SMTP

  test('a draft written over MCP is continued in the editor, sent, and leaves Drafts', async ({ page, accounts, playwright, baseURL }) => {
    const aid = accounts.flows.id
    await openMailbox(page, accounts.flows)
    const client = await api(page.request)
    const { token, info } = await client.post('/api/agent-tokens',
      { name: 'e2e drafter', scopes: ['draft'], expires_days: 30, password: UI_PASSWORD })
    const agent = await playwright.request.newContext({ baseURL })
    const subject = `Agent draft ${Date.now()}`
    const saved = await mcp(agent, token)('tools/call', {
      name: 'create_draft',
      arguments: { account: aid, to: [`Recipient <${user('rcpt')}>`], subject, body: 'Written by an agent.' },
    })
    expect(saved.body.result.isError).toBe(false)
    // The draft is queued for the server's Drafts folder and arrives with a sync.
    await expect.poll(async () => {
      await client.post(`/api/accounts/${aid}/sync`)
      return count(client, aid, `in:drafts subject:"${subject}"`)
    }, { timeout: 60_000, intervals: [2000] }).toBe(1)

    await page.reload()
    const nav = page.locator('nav.sidebar')
    const drafts = nav.getByRole('button', { name: /^Drafts\b/ })
    if (!await drafts.isVisible()) await nav.getByRole('button', { name: 'More', exact: true }).click()
    await drafts.click()
    await row(page, subject).click()
    await page.getByRole('button', { name: 'Edit draft' }).click()
    const dialog = page.getByRole('dialog', { name: 'Draft' })
    await expect(dialog.locator('#compose-to')).toHaveValue(new RegExp(user('rcpt').replace(/[.]/g, '\\.')))
    await expect(dialog.locator('#compose-subject')).toHaveValue(subject)
    const body = dialog.getByLabel('Message')
    await expect(body).toHaveValue(/^Written by an agent\./)
    await body.fill('Written by an agent. Read and approved by a person.')
    await dialog.getByRole('button', { name: 'Send' }).click()
    await expect(page.locator('.undo-toast')).toContainText('Message sent')
    await expect(dialog).toHaveCount(0)

    // Delivered once, with the person's edit; the draft has left Drafts for Trash.
    await expect.poll(() => mailpitSearch(subject).map(m => m.Snippet)).toEqual(
      [expect.stringContaining('Read and approved by a person.')])
    await expect.poll(async () => {
      await client.post(`/api/accounts/${aid}/sync`)
      return [await count(client, aid, `in:drafts subject:"${subject}"`),
              await count(client, aid, `in:trash subject:"${subject}"`)]
    }, { timeout: 60_000, intervals: [2000] }).toEqual([0, 1])
    await client.delete(`/api/agent-tokens/${info.id}`)
    await agent.dispose()
  })
})
