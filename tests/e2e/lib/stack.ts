/** Talking to the stack outside the browser: the API with a signed-in
 *  session, the containers, the seeding script. */
import { execFileSync } from 'node:child_process'
import path from 'node:path'
import { expect, type APIRequestContext } from '@playwright/test'
import { APP_CONTAINER, E2E_DIR, MAILPIT_CONTAINER, SEED_IMAP_HOST, SEED_IMAP_PORT, USER_PREFIX } from './env'

/** The one-time setup code of a fresh metomail. */
export function setupCode(): string {
  return execFileSync('docker', ['exec', APP_CONTAINER, 'metomail', 'setup-code'], { encoding: 'utf8' }).trim()
}

/** Empty and refill the test mailboxes; returns what the seeder reports. */
export function seedMailboxes(): Record<string, { user: string; inbox: number }> {
  const out = execFileSync('python3', [path.join(E2E_DIR, 'fixtures', 'seed.py'),
    '--host', SEED_IMAP_HOST, '--port', String(SEED_IMAP_PORT), '--prefix', USER_PREFIX], { encoding: 'utf8' })
  return JSON.parse(out)
}

export interface MailpitMessage { ID: string; Subject: string; To: { Address: string }[]; Snippet: string }

/** Messages the SMTP sink received whose subject matches. */
export function mailpitSearch(subject: string): MailpitMessage[] {
  const url = `http://127.0.0.1:8025/api/v1/search?query=${encodeURIComponent(`subject:"${subject}"`)}`
  const out = execFileSync('docker', ['exec', MAILPIT_CONTAINER, 'wget', '-qO-', url], { encoding: 'utf8' })
  return (JSON.parse(out).messages ?? []) as MailpitMessage[]
}

/** A signed-in API client: the session cookie comes with ``request`` (a
 *  page's or context's), the CSRF token from /api/auth/status. */
export async function api(request: APIRequestContext) {
  const status = await (await request.get('/api/auth/status')).json()
  const headers = { 'x-csrf-token': status.csrf_token ?? '' }
  const call = async (method: 'get' | 'post' | 'delete', url: string, data?: unknown) => {
    const res = await request[method](url, { headers, data })
    if (!res.ok()) throw new Error(`${method.toUpperCase()} ${url}: ${res.status()} ${await res.text()}`)
    return res.json()
  }
  return {
    get: (url: string) => call('get', url),
    post: (url: string, data?: unknown) => call('post', url, data),
    delete: (url: string) => call('delete', url),
  }
}

export type Api = Awaited<ReturnType<typeof api>>

/** Wait until every account has finished a sync since ``since`` (epoch s). */
export async function waitForSync(client: Api, ids: string[], since = 0, timeout = 90_000): Promise<void> {
  await expect.poll(async () => {
    const all = await client.get('/api/sync/status')
    return ids.map(id => {
      const s = all[id]
      if (s?.state === 'error') throw new Error(`sync of ${id} failed: ${s.error}`)
      return s && s.state !== 'syncing' && s.last_success > since ? 'done' : (s?.state ?? 'missing')
    })
  }, { timeout, intervals: [500] }).toEqual(ids.map(() => 'done'))
}

/** Conversations (or messages) a query lists for an account. */
export async function count(client: Api, id: string, q: string, conversation = true): Promise<number> {
  const params = new URLSearchParams({ q, page: '0', page_size: '1', conversation: String(conversation) })
  const page = await client.get(`/api/accounts/${id}/threads?${params}`)
  return page.total
}
