// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { setCsrfToken, type AgentToken } from './api'
import { Settings, type SettingsTab } from './Settings'

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn()
  setCsrfToken('csrf-1')
})
afterEach(() => {
  setCsrfToken(null)
  cleanup()
  vi.unstubAllGlobals()
  delete (navigator as { clipboard?: unknown }).clipboard
})

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

/** A fake API: "METHOD path" → [status, body]; records requests. */
function api(routes: Record<string, [number, unknown]>) {
  const calls: { method: string; path: string; body: unknown; csrf: string | null }[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = input.replace(/^\/api/, '')
    const method = init?.method ?? 'GET'
    const headers = (init?.headers ?? {}) as Record<string, string>
    calls.push({ method, path, body: init?.body ? JSON.parse(init.body as string) : undefined,
                 csrf: headers['X-CSRF-Token'] ?? null })
    const route = routes[`${method} ${path}`]
    return route ? json(route[1], route[0]) : json({ detail: 'not found' }, 404)
  }))
  return calls
}

const now = Math.floor(Date.now() / 1000)
const DAY = 86_400
const token = (over: Partial<AgentToken>): AgentToken => ({
  id: 't', name: 'Agent', prefix: 'mm_00000000', scopes: ['read'], created: now - DAY,
  last_used: null, expires: null, ...over,
})
const LAPTOP = token({ id: 't1', name: 'Claude Code on laptop', prefix: 'mm_ab12cd34',
                       scopes: ['read', 'organize', 'draft'], created: now - 2 * DAY,
                       last_used: now - 3600, expires: now + 80 * DAY })
const OLD = token({ id: 't2', name: 'Old Cursor', prefix: 'mm_9f8e7d6c', scopes: ['read', 'send'],
                    created: now - 400 * DAY, last_used: null, expires: now - 5 * DAY })
const SECRET = 'mm_1a2b3c4dQw3rTyu1oPaSdFgHjKlZxCvBnM0123'

function settings(tab: SettingsTab = 'agents', authEnabled: boolean | null = false, onClose: () => void = () => {},
                  agents?: { recipients_per_hour: number; max_recipients: number }) {
  // null: /api/config could not be loaded.
  const config = authEnabled === null ? null
    : { version: 't', auth_enabled: authEnabled, translation: { enabled: false, host: null }, sync_interval: 60,
        ...(agents ? { agents } : {}) }
  return render(<Settings accounts={[]} config={config} prefs={null} onPrefs={() => {}}
                          onAccountsChanged={async () => {}} onAllowedChanged={() => {}}
                          onAddAccount={() => {}} onSignOut={() => {}} onClose={onClose} initialTab={tab} />)
}

const item = (name: string) => screen.getByText(name).closest('li') as HTMLElement
const createButton = () => screen.getByRole('button', { name: 'Create token' }) as HTMLButtonElement

describe('Settings → Agents', () => {
  it('is a tab like the others', async () => {
    api({ 'GET /agent-tokens': [200, { tokens: [] }] })
    settings('general')
    fireEvent.click(screen.getByRole('tab', { name: 'Agents' }))
    expect(screen.getByRole('tab', { name: 'Agents' }).getAttribute('aria-selected')).toBe('true')
    await screen.findByText('No agent tokens yet.')
    expect(screen.getByText(/through metomail's MCP endpoint/)).toBeTruthy()
  })

  it('lists tokens: what each may do, when it was used, when it expires', async () => {
    api({ 'GET /agent-tokens': [200, { tokens: [OLD, LAPTOP, token({ id: 't3', name: 'Codex', prefix: 'mm_00ff00ff' })] }] })
    settings()
    await screen.findByText('Claude Code on laptop')

    const laptop = within(item('Claude Code on laptop'))
    expect(laptop.getByText('mm_ab12cd34…')).toBeTruthy()
    expect(laptop.getByText('Read, organize, drafts')).toBeTruthy()
    expect(laptop.queryByText('Never')).toBeNull()        // used an hour ago, expires in 80 days
    expect(laptop.queryByText('Expired')).toBeNull()

    const old = within(item('Old Cursor'))
    expect(old.getByText('Read, send')).toBeTruthy()
    expect(old.getByText('Expired')).toBeTruthy()
    expect(old.getByText('Never')).toBeTruthy()           // last used

    const codex = within(item('Codex'))
    expect(codex.getByText('Read')).toBeTruthy()
    expect(codex.getAllByText('Never')).toHaveLength(2)   // never used, never expires

    // Newest first, whatever order the server sent.
    const names = screen.getAllByRole('listitem').map(li => li.querySelector('.settings-pref-label')?.firstChild?.textContent)
    expect(names).toEqual(['Codex', 'Claude Code on laptop', 'Old Cursor'])
  })

  it('says so when there are none', async () => {
    api({ 'GET /agent-tokens': [200, { tokens: [] }] })
    settings()
    expect(await screen.findByText('No agent tokens yet.')).toBeTruthy()
    expect(screen.queryByRole('list')).toBeNull()
  })

  it('shows the warning only while Send is checked', async () => {
    api({ 'GET /agent-tokens': [200, { tokens: [] }] })
    settings()
    await screen.findByText('No agent tokens yet.')
    const warning = /can be talked into sending by the mail it reads/
    expect(screen.queryByText(warning)).toBeNull()
    const send = screen.getByLabelText('Send mail as you') as HTMLInputElement
    expect(send.checked).toBe(false)
    fireEvent.click(send)
    expect(screen.getByText(warning)).toBeTruthy()
    fireEvent.click(send)
    expect(screen.queryByText(warning)).toBeNull()
  })

  it('creates a token: the name trimmed, scopes without read, the expiry in days', async () => {
    const calls = api({
      'GET /agent-tokens': [200, { tokens: [] }],
      'POST /agent-tokens': [201, { token: SECRET, info: token({ id: 'n1', name: 'Claude Code on laptop' }) }],
    })
    settings()
    await screen.findByText('No agent tokens yet.')

    // Reading is always on and cannot be turned off.
    const read = screen.getByLabelText('Search and read: always') as HTMLInputElement
    expect(read.checked && read.disabled).toBe(true)
    expect((screen.getByLabelText(/^Organize/) as HTMLInputElement).checked).toBe(true)
    expect((screen.getByLabelText(/^Write drafts/) as HTMLInputElement).checked).toBe(true)
    expect((screen.getByLabelText('Expires') as HTMLSelectElement).value).toBe('90')

    expect(createButton().disabled).toBe(true)
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: '   ' } })
    expect(createButton().disabled).toBe(true)
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: '  Claude Code on laptop ' } })
    expect(createButton().disabled).toBe(false)
    fireEvent.click(createButton())
    // In flight: no second request.
    expect(screen.getByRole('button', { name: 'Creating…' }).hasAttribute('disabled')).toBe(true)

    await screen.findByText('Copy it now: it is not shown again.')
    const posts = calls.filter(c => c.method === 'POST')
    expect(posts).toHaveLength(1)
    expect(posts[0].path).toBe('/agent-tokens')
    expect(posts[0].body).toEqual({ name: 'Claude Code on laptop', scopes: ['organize', 'draft'], expires_days: 90 })
    expect(posts[0].csrf).toBe('csrf-1')
  })

  it('asks for the login password when sign-in is on, and forgets it after', async () => {
    const calls = api({
      'GET /agent-tokens': [200, { tokens: [] }],
      'POST /agent-tokens': [201, { token: SECRET, info: token({ id: 'p1', name: 'Pw' }) }],
    })
    settings('agents', true)
    await screen.findByText('No agent tokens yet.')
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Pw' } })
    expect(createButton().disabled).toBe(true)
    const password = screen.getByLabelText('Your metomail password') as HTMLInputElement
    expect(password.type).toBe('password')
    expect(password.autocomplete).toBe('current-password')
    fireEvent.change(password, { target: { value: 'hunter22 hunter22' } })
    expect(createButton().disabled).toBe(false)
    fireEvent.click(createButton())
    await screen.findByText('Copy it now: it is not shown again.')
    expect(calls.find(c => c.method === 'POST')?.body).toEqual(
      { name: 'Pw', scopes: ['organize', 'draft'], expires_days: 90, password: 'hunter22 hunter22' })
    fireEvent.click(screen.getByRole('button', { name: 'Done' }))
    expect((screen.getByLabelText('Your metomail password') as HTMLInputElement).value).toBe('')
  })

  it('shows the refusal of a wrong password', async () => {
    api({
      'GET /agent-tokens': [200, { tokens: [] }],
      'POST /agent-tokens': [403, { detail: 'The password is wrong' }],
    })
    settings('agents', true)
    await screen.findByText('No agent tokens yet.')
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Pw' } })
    fireEvent.change(screen.getByLabelText('Your metomail password'), { target: { value: 'nope nope' } })
    fireEvent.click(createButton())
    await screen.findByText('The password is wrong')
  })

  it('says what an agent may send, and offers no Send when the server allows none', async () => {
    api({ 'GET /agent-tokens': [200, { tokens: [] }] })
    const { unmount } = settings('agents', false, () => {}, { recipients_per_hour: 50, max_recipients: 20 })
    await screen.findByText('No agent tokens yet.')
    fireEvent.click(screen.getByLabelText('Send mail as you'))
    expect(screen.getByRole('note').textContent).toMatch(/at most 50 people\s+an hour, and 20 in one message/)
    unmount()
    api({ 'GET /agent-tokens': [200, { tokens: [] }] })
    settings('agents', false, () => {}, { recipients_per_hour: 0, max_recipients: 20 })
    await screen.findByText('No agent tokens yet.')
    const send = screen.getByLabelText('Send mail as you') as HTMLInputElement
    expect(send.disabled).toBe(true)
    expect(screen.getByText(/Agents may not send on this server/)).toBeTruthy()
  })

  it('leaves the HTTP API off unless ticked, and lists it', async () => {
    const calls = api({
      'GET /agent-tokens': [200, { tokens: [token({ id: 's1', name: 'Script', scopes: ['read', 'api'] })] }],
      'POST /agent-tokens': [201, { token: SECRET, info: token({ id: 'n2', name: 'Cron' }) }],
    })
    settings()
    expect(await screen.findByText('Read, HTTP API')).toBeTruthy()
    const box = screen.getByLabelText(/^Also the HTTP API/) as HTMLInputElement
    expect(box.checked).toBe(false)
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Cron' } })
    fireEvent.click(box)
    fireEvent.click(createButton())
    await screen.findByText('Copy it now: it is not shown again.')
    expect(calls.find(c => c.method === 'POST')?.body).toMatchObject({ scopes: ['organize', 'draft', 'api'] })
  })

  it('sends only what was checked, and null for Never', async () => {
    const calls = api({
      'GET /agent-tokens': [200, { tokens: [] }],
      'POST /agent-tokens': [201, { token: SECRET, info: token({ id: 'n1', name: 'Sender' }) }],
    })
    settings()
    await screen.findByText('No agent tokens yet.')
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Sender' } })
    fireEvent.click(screen.getByLabelText(/^Organize/))
    fireEvent.click(screen.getByLabelText('Send mail as you'))
    fireEvent.change(screen.getByLabelText('Expires'), { target: { value: 'never' } })
    fireEvent.click(createButton())
    await screen.findByText('Copy it now: it is not shown again.')
    expect(calls.find(c => c.method === 'POST')?.body).toEqual({ name: 'Sender', scopes: ['draft', 'send'], expires_days: null })

    fireEvent.click(screen.getByRole('button', { name: 'Done' }))
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Reader' } })
    fireEvent.click(screen.getByLabelText(/^Organize/))
    fireEvent.click(screen.getByLabelText(/^Write drafts/))
    fireEvent.change(screen.getByLabelText('Expires'), { target: { value: '365' } })
    fireEvent.click(createButton())
    await screen.findByText('Copy it now: it is not shown again.')
    expect(calls.filter(c => c.method === 'POST')[1].body).toEqual({ name: 'Reader', scopes: [], expires_days: 365 })
  })

  it('shows the secret once, with both setups filled in, until Done', async () => {
    api({
      'GET /agent-tokens': [200, { tokens: [] }],
      'POST /agent-tokens': [201, { token: SECRET, info: token({ id: 'n1', name: 'Claude Code on laptop', scopes: ['read', 'draft'] }) }],
    })
    settings()
    await screen.findByText('No agent tokens yet.')
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Claude Code on laptop' } })
    fireEvent.click(createButton())
    await screen.findByText('Copy it now: it is not shown again.')

    const field = screen.getByLabelText('Token') as HTMLInputElement
    expect(field.value).toBe(SECRET)
    expect(field.readOnly).toBe(true)
    expect(document.activeElement).toBe(field)

    const url = `${window.location.origin}/mcp`
    const command = screen.getByLabelText('Claude Code') as HTMLTextAreaElement
    expect(command.tagName).toBe('TEXTAREA')
    expect(command.readOnly).toBe(true)
    expect(command.value).toBe(
      `claude mcp add --transport http metomail "${url}" --header "Authorization: Bearer ${SECRET}"`)
    const json = screen.getByLabelText(/^JSON \(for clients configured with a URL and headers/) as HTMLTextAreaElement
    expect(json.readOnly).toBe(true)
    const config = json.value
    expect(json.rows).toBe(config.split('\n').length)
    expect(JSON.parse(config)).toEqual({
      mcpServers: { metomail: { type: 'http', url, headers: { Authorization: `Bearer ${SECRET}` } } },
    })
    expect(config).toContain('\n    "metomail": {')   // pretty-printed
    expect(screen.getByText('Codex, Claude Desktop and others: see docs/agents.md.')).toBeTruthy()
    // The new token is in the list straight away.
    expect(within(item('Claude Code on laptop')).getByText('Read, drafts')).toBeTruthy()
    // No form for another token while this one is on screen.
    expect(screen.queryByRole('button', { name: 'Create token' })).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Done' }))
    expect(document.body.textContent).not.toContain(SECRET)
    expect(screen.queryByText('Copy it now: it is not shown again.')).toBeNull()
    // The form is back, empty and with the defaults, and has the focus.
    expect((screen.getByLabelText('Name') as HTMLInputElement).value).toBe('')
    expect(document.activeElement).toBe(screen.getByLabelText('Name'))
    expect((screen.getByLabelText('Send mail as you') as HTMLInputElement).checked).toBe(false)
  })

  it('copies to the clipboard, or selects the text where there is none', async () => {
    api({
      'GET /agent-tokens': [200, { tokens: [] }],
      'POST /agent-tokens': [201, { token: SECRET, info: token({ id: 'n1', name: 'A' }) }],
    })
    const writeText = vi.fn(async () => {})
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    settings()
    await screen.findByText('No agent tokens yet.')
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'A' } })
    fireEvent.click(createButton())
    await screen.findByText('Copy it now: it is not shown again.')

    fireEvent.click(screen.getByRole('button', { name: 'Copy token' }))
    await screen.findByText('Copied')
    expect(writeText).toHaveBeenLastCalledWith(SECRET)
    fireEvent.click(screen.getByRole('button', { name: 'Copy Claude Code command' }))
    await waitFor(() => expect(writeText).toHaveBeenLastCalledWith(expect.stringContaining('claude mcp add')))
    fireEvent.click(screen.getByRole('button', { name: 'Copy JSON configuration' }))
    await waitFor(() => expect(writeText).toHaveBeenLastCalledWith(expect.stringContaining('"mcpServers"')))

    // Plain http on another host has no clipboard API.
    delete (navigator as { clipboard?: unknown }).clipboard
    const field = screen.getByLabelText('Token') as HTMLInputElement
    field.blur()
    field.setSelectionRange(0, 0)
    fireEvent.click(screen.getByRole('button', { name: 'Copy token' }))
    await screen.findByText(/Selected: press Ctrl\+C/)
    expect(document.activeElement).toBe(field)
    expect([field.selectionStart, field.selectionEnd]).toEqual([0, SECRET.length])
  })

  it('shows a refusal inline and keeps the form as it was', async () => {
    api({
      'GET /agent-tokens': [200, { tokens: [] }],
      'POST /agent-tokens': [400, { detail: 'The name is too long.' }],
    })
    settings()
    await screen.findByText('No agent tokens yet.')
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Mine' } })
    fireEvent.click(createButton())
    expect((await screen.findByRole('alert')).textContent).toBe('The name is too long.')
    expect((screen.getByLabelText('Name') as HTMLInputElement).value).toBe('Mine')
    expect(createButton().disabled).toBe(false)
  })

  it('shows why the list could not be loaded instead of an empty list', async () => {
    api({ 'GET /agent-tokens': [500, { detail: 'Database is locked' }] })
    settings()
    expect((await screen.findByRole('alert')).textContent).toBe('Database is locked')
    expect(screen.queryByText('No agent tokens yet.')).toBeNull()
    expect(screen.queryByText('Loading…')).toBeNull()
  })

  it('revokes after confirming, and not when cancelled', async () => {
    const calls = api({
      'GET /agent-tokens': [200, { tokens: [LAPTOP, OLD] }],
      'DELETE /agent-tokens/t2': [200, { ok: true }],
    })
    const confirm = vi.fn(() => false)
    vi.stubGlobal('confirm', confirm)
    settings()
    await screen.findByText('Old Cursor')

    fireEvent.click(screen.getByRole('button', { name: 'Revoke Old Cursor (mm_9f8e7d6c)' }))
    expect(confirm).toHaveBeenCalledWith('Revoke "Old Cursor" (mm_9f8e7d6c)? The agent loses access at once.')
    expect(calls.filter(c => c.method === 'DELETE')).toHaveLength(0)
    expect(screen.getByText('Old Cursor')).toBeTruthy()

    confirm.mockReturnValue(true)
    fireEvent.click(screen.getByRole('button', { name: 'Revoke Old Cursor (mm_9f8e7d6c)' }))
    await waitFor(() => expect(screen.queryByText('Old Cursor')).toBeNull())
    const deletes = calls.filter(c => c.method === 'DELETE')
    expect(deletes.map(c => c.path)).toEqual(['/agent-tokens/t2'])
    expect(deletes[0].csrf).toBe('csrf-1')
    expect(screen.getByText('Claude Code on laptop')).toBeTruthy()
  })

  it('keeps a token whose revocation failed, and says why', async () => {
    api({
      'GET /agent-tokens': [200, { tokens: [LAPTOP] }],
      'DELETE /agent-tokens/t1': [500, { detail: 'Could not write the token store' }],
    })
    vi.stubGlobal('confirm', vi.fn(() => true))
    settings()
    await screen.findByText('Claude Code on laptop')
    fireEvent.click(screen.getByRole('button', { name: 'Revoke Claude Code on laptop (mm_ab12cd34)' }))
    expect((await screen.findByRole('alert')).textContent).toBe('Could not write the token store')
    expect(screen.getByText('Claude Code on laptop')).toBeTruthy()
  })

  it('revoking the token on screen takes its secret away too', async () => {
    api({
      'GET /agent-tokens': [200, { tokens: [] }],
      'POST /agent-tokens': [201, { token: SECRET, info: token({ id: 'n1', name: 'Oops' }) }],
      'DELETE /agent-tokens/n1': [200, { ok: true }],
    })
    vi.stubGlobal('confirm', vi.fn(() => true))
    settings()
    await screen.findByText('No agent tokens yet.')
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Oops' } })
    fireEvent.click(createButton())
    await screen.findByText('Copy it now: it is not shown again.')
    fireEvent.click(screen.getByRole('button', { name: 'Revoke Oops (mm_00000000)' }))
    await screen.findByText('No agent tokens yet.')
    expect(document.body.textContent).not.toContain(SECRET)
    expect(screen.getByRole('button', { name: 'Create token' })).toBeTruthy()
  })

  it('a token already gone is taken off the list, not reported', async () => {
    api({
      'GET /agent-tokens': [200, { tokens: [LAPTOP] }],
      'DELETE /agent-tokens/t1': [404, { detail: 'No such token' }],
    })
    vi.stubGlobal('confirm', vi.fn(() => true))
    settings()
    await screen.findByText('Claude Code on laptop')
    fireEvent.click(screen.getByRole('button', { name: 'Revoke Claude Code on laptop (mm_ab12cd34)' }))
    await screen.findByText('No agent tokens yet.')
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('tells tokens with one name apart by their prefix', async () => {
    const twin = { ...LAPTOP, id: 't9', prefix: 'mm_77777777', created: now - DAY }
    const calls = api({
      'GET /agent-tokens': [200, { tokens: [LAPTOP, twin] }],
      'DELETE /agent-tokens/t9': [200, { ok: true }],
    })
    const confirm = vi.fn(() => true)
    vi.stubGlobal('confirm', confirm)
    settings()
    await screen.findAllByText('Claude Code on laptop')
    fireEvent.click(screen.getByRole('button', { name: 'Revoke Claude Code on laptop (mm_77777777)' }))
    expect(confirm).toHaveBeenCalledWith('Revoke "Claude Code on laptop" (mm_77777777)? The agent loses access at once.')
    await waitFor(() => expect(screen.queryByRole('button', { name: /mm_77777777/ })).toBeNull())
    expect(calls.filter(c => c.method === 'DELETE').map(c => c.path)).toEqual(['/agent-tokens/t9'])
    expect(screen.getByRole('button', { name: 'Revoke Claude Code on laptop (mm_ab12cd34)' })).toBeTruthy()
  })

  it('keeps each Revoke off until its own request is answered', async () => {
    const answers: Record<string, () => void> = {}
    vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
      if ((init?.method ?? 'GET') === 'GET') return Promise.resolve(json({ tokens: [LAPTOP, OLD] }))
      const id = input.split('/').pop() as string
      return new Promise<Response>(res => { answers[id] = () => res(json({ ok: true })) })
    }))
    vi.stubGlobal('confirm', vi.fn(() => true))
    settings()
    await screen.findByText('Old Cursor')
    const laptop = () => screen.queryByRole('button', { name: /^Revoke Claude Code/ }) as HTMLButtonElement | null
    const old = () => screen.queryByRole('button', { name: /^Revoke Old Cursor/ }) as HTMLButtonElement | null
    fireEvent.click(laptop()!)
    fireEvent.click(old()!)
    await waitFor(() => expect(Object.keys(answers).sort()).toEqual(['t1', 't2']))
    expect(laptop()!.disabled && old()!.disabled).toBe(true)
    await act(async () => { answers.t1() })
    expect(laptop()).toBeNull()
    expect(old()!.disabled).toBe(true)     // still waiting for its own answer
    await act(async () => { answers.t2() })
    expect(old()).toBeNull()
  })

  it('says what failed when an error page has no JSON and no status text', async () => {
    vi.stubGlobal('fetch', vi.fn(async () =>
      new Response('<html>Bad gateway</html>', { status: 502, statusText: '', headers: { 'Content-Type': 'text/html' } })))
    settings()
    expect((await screen.findByRole('alert')).textContent).toBe('Request failed (HTTP 502)')
    expect(screen.queryByText('Loading…')).toBeNull()
  })

  it('a list that could not be loaded is loaded again after a token is made, not shown as that one', async () => {
    const fresh = token({ id: 'n1', name: 'Fresh', prefix: 'mm_f0f0f0f0', created: now })
    const routes: Record<string, [number, unknown]> = {
      'GET /agent-tokens': [500, { detail: 'Database is locked' }],
      'POST /agent-tokens': [201, { token: SECRET, info: fresh }],
    }
    api(routes)
    settings()
    await screen.findByText('Database is locked')
    const make = async () => {
      fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Fresh' } })
      fireEvent.click(createButton())
      await screen.findByText('Copy it now: it is not shown again.')
    }
    await make()
    // Still not loaded: still said, and no list of the new token alone.
    expect((await screen.findByRole('alert')).textContent).toBe('Database is locked')
    expect(screen.queryAllByRole('listitem')).toHaveLength(0)

    fireEvent.click(screen.getByRole('button', { name: 'Done' }))
    routes['GET /agent-tokens'] = [200, { tokens: [LAPTOP, fresh] }]
    await make()
    await waitFor(() => expect(screen.getAllByRole('listitem')).toHaveLength(2))
    expect(screen.queryByRole('alert')).toBeNull()
  })

  describe('a token shown once', () => {
    const show = async (onClose: () => void) => {
      api({
        'GET /agent-tokens': [200, { tokens: [] }],
        'POST /agent-tokens': [201, { token: SECRET, info: token({ id: 'n1', name: 'A' }) }],
      })
      settings('agents', false, onClose)
      await screen.findByText('No agent tokens yet.')
      fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'A' } })
      fireEvent.click(createButton())
      await screen.findByText('Copy it now: it is not shown again.')
    }
    const QUESTION = 'Close Settings? The token is not shown again.'

    it('is not dropped by Escape, a click beside the dialog or Close without asking', async () => {
      const onClose = vi.fn()
      const confirm = vi.fn(() => false)
      vi.stubGlobal('confirm', confirm)
      await show(onClose)
      fireEvent.keyDown(window, { key: 'Escape' })
      fireEvent.click(document.querySelector('.settings-overlay') as HTMLElement)
      fireEvent.click(screen.getByRole('button', { name: 'Close' }))
      expect(confirm.mock.calls).toEqual([[QUESTION], [QUESTION], [QUESTION]])
      expect(onClose).not.toHaveBeenCalled()
      expect((screen.getByLabelText('Token') as HTMLInputElement).value).toBe(SECRET)

      confirm.mockReturnValue(true)
      fireEvent.keyDown(window, { key: 'Escape' })
      expect(onClose).toHaveBeenCalledTimes(1)
    })

    it('nor by another tab', async () => {
      const onClose = vi.fn()
      const confirm = vi.fn(() => false)
      vi.stubGlobal('confirm', confirm)
      await show(onClose)
      fireEvent.click(screen.getByRole('tab', { name: 'General' }))
      expect(confirm).toHaveBeenCalledWith('Leave this tab? The token is not shown again.')
      expect(screen.getByRole('tab', { name: 'Agents' }).getAttribute('aria-selected')).toBe('true')
      expect(screen.getByLabelText('Token')).toBeTruthy()
      // Left after all: the token is gone, and closing asks nothing more.
      confirm.mockReturnValue(true)
      fireEvent.click(screen.getByRole('tab', { name: 'General' }))
      expect(screen.queryByLabelText('Token')).toBeNull()
      confirm.mockClear()
      fireEvent.keyDown(window, { key: 'Escape' })
      expect(confirm).not.toHaveBeenCalled()
      expect(onClose).toHaveBeenCalledTimes(1)
    })

    it('asks while it is being made, and not once Done forgot it', async () => {
      let answer: (r: Response) => void = () => {}
      vi.stubGlobal('fetch', vi.fn((_input: string, init?: RequestInit) =>
        (init?.method ?? 'GET') === 'GET' ? Promise.resolve(json({ tokens: [] }))
          : new Promise<Response>(res => { answer = res })))
      const onClose = vi.fn()
      const confirm = vi.fn(() => false)
      vi.stubGlobal('confirm', confirm)
      settings('agents', false, onClose)
      await screen.findByText('No agent tokens yet.')
      fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'A' } })
      fireEvent.click(createButton())
      await act(async () => {})
      fireEvent.keyDown(window, { key: 'Escape' })
      expect(confirm).toHaveBeenCalledWith(QUESTION)
      expect(onClose).not.toHaveBeenCalled()
      await act(async () => { answer(json({ token: SECRET, info: token({ id: 'n1', name: 'A' }) }, 201)) })
      fireEvent.click(await screen.findByRole('button', { name: 'Done' }))
      confirm.mockClear()
      fireEvent.keyDown(window, { key: 'Escape' })
      expect(confirm).not.toHaveBeenCalled()
      expect(onClose).toHaveBeenCalledTimes(1)
    })
  })

  it('asks for the password when the server config could not be loaded', async () => {
    api({ 'GET /agent-tokens': [200, { tokens: [] }] })
    settings('agents', null)
    await screen.findByText('No agent tokens yet.')
    expect(screen.getByLabelText('Your metomail password')).toBeTruthy()
    cleanup()
    api({ 'GET /agent-tokens': [200, { tokens: [] }] })
    settings('agents', false)
    await screen.findByText('No agent tokens yet.')
    expect(screen.queryByLabelText('Your metomail password')).toBeNull()
  })

  it('keeps the focus on the list when a revoke takes the focused row away', async () => {
    const third = token({ id: 't3', name: 'Codex', prefix: 'mm_00ff00ff', created: now })
    api({
      'GET /agent-tokens': [200, { tokens: [third, LAPTOP, OLD] }],   // newest first: Codex, laptop, Old
      'DELETE /agent-tokens/t1': [200, { ok: true }],
      'DELETE /agent-tokens/t2': [200, { ok: true }],
      'DELETE /agent-tokens/t3': [200, { ok: true }],
    })
    vi.stubGlobal('confirm', vi.fn(() => true))
    settings()
    await screen.findByText('Old Cursor')
    // The focus moves in an effect: a moment after the row is gone.
    const focused = (role: string, name: string | RegExp) =>
      waitFor(() => expect(document.activeElement).toBe(screen.getByRole(role, { name })))
    const revoke = async (name: RegExp) => {
      const button = screen.getByRole('button', { name }) as HTMLButtonElement
      button.focus()
      fireEvent.click(button)
      button.blur()   // disabled while it waits, as a browser takes the focus from it
      await waitFor(() => expect(screen.queryByRole('button', { name })).toBeNull())
    }
    await revoke(/^Revoke Claude Code/)        // the middle one: the next row's button
    await focused('button', /^Revoke Old Cursor/)
    await revoke(/^Revoke Old Cursor/)         // the last one: the previous row's
    await focused('button', /^Revoke Codex/)
    await revoke(/^Revoke Codex/)              // none left: the heading
    await focused('heading', 'Tokens')
  })

  it('asks the browser before a reload or closing the tab while the token is held', async () => {
    api({
      'GET /agent-tokens': [200, { tokens: [] }],
      'POST /agent-tokens': [201, { token: SECRET, info: token({ id: 'n1', name: 'A' }) }],
    })
    settings()
    await screen.findByText('No agent tokens yet.')
    const unload = () => {
      const e = new Event('beforeunload', { cancelable: true })
      window.dispatchEvent(e)
      return e.defaultPrevented
    }
    expect(unload()).toBe(false)
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'A' } })
    fireEvent.click(createButton())
    await screen.findByText('Copy it now: it is not shown again.')
    expect(unload()).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: 'Done' }))
    expect(unload()).toBe(false)
  })
})
