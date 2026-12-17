// @vitest-environment jsdom
// What Compose, Reply and Forward put in a message (compose-and-send audit,
// December 2026).
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Account, Message, ThreadDetail } from './api'

vi.mock('./api', async importOriginal => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    listAccounts: vi.fn(), serverConfig: vi.fn(), getPreferences: vi.fn(), allowedImages: vi.fn(),
    subscribeSync: vi.fn(() => () => {}), googleReturn: vi.fn(() => null), sidebar: vi.fn(),
    listThreads: vi.fn(), snippets: vi.fn(), getThread: vi.fn(), getMessage: vi.fn(), act: vi.fn(),
    attachments: vi.fn(), addresses: vi.fn(), send: vi.fn(), translate: vi.fn(),
    replyReferences: vi.fn(),
  }
})

import * as api from './api'
import App from './App'
import { ComposeDialog } from './ComposeDialog'

const m = vi.mocked(api)
const ME = 'ada@example.com'
const ACCOUNT = {
  id: 'ada', email: ME, name: 'Ada', provider: 'generic', topology: 'folders',
  imap: { host: 'imap.example.com', port: 993, security: 'ssl', username: ME },
  smtp: { host: 'smtp.example.com', port: 465, security: 'ssl', username: ME },
  roles: { inbox: 'INBOX', sent: 'Sent' }, separator: '/', gmail_labels: false, signature: '',
  sync_enabled: true, save_sent: true, auth: 'password', created: 0,
  status: { state: 'idle' },
} as unknown as Account

beforeAll(() => {
  // jsdom has no layout and no media queries.
  Element.prototype.scrollIntoView = vi.fn()
  globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} } as never
  window.matchMedia = vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })) as never
})
beforeEach(() => {
  localStorage.clear()
  m.addresses.mockResolvedValue([])
  m.send.mockResolvedValue({ message_id: '<x@example.com>' })
  m.attachments.mockResolvedValue([])
  m.replyReferences.mockRejectedValue(new Error('not found'))
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

const body = () => screen.getByLabelText('Message') as HTMLTextAreaElement
const toField = () => document.getElementById('compose-to') as HTMLInputElement

// --- ComposeDialog --------------------------------------------------------------------------

describe('ComposeDialog', () => {
  it('a closed new message is resumed', () => {
    vi.useFakeTimers()
    render(<ComposeDialog account={ACCOUNT} data={{ mode: 'compose' }} onClose={() => {}} onSent={() => {}} />)
    fireEvent.change(body(), { target: { value: 'half-written' } })
    act(() => { vi.advanceTimersByTime(2000) })
    fireEvent.click(screen.getByLabelText('Close'))
    cleanup()
    render(<ComposeDialog account={ACCOUNT} data={{ mode: 'compose' }} onClose={() => {}} onSent={() => {}} />)
    expect(body().value).toBe('half-written')
  })

  it('Ctrl+Enter while a send is in flight does not send the message a second time', async () => {
    m.send.mockReturnValue(new Promise(() => {})) // slow SMTP server
    render(<ComposeDialog account={ACCOUNT} onClose={() => {}} onSent={() => {}}
                          data={{ mode: 'compose', to: 'bob@example.org', subject: 'Contract' }} />)
    const dialog = screen.getByRole('dialog')
    fireEvent.keyDown(dialog, { key: 'Enter', ctrlKey: true })
    fireEvent.keyDown(dialog, { key: 'Enter', ctrlKey: true }) // impatient second press / key repeat
    await act(async () => {})
    expect(m.send).toHaveBeenCalledTimes(1)
  })

  it('a discarded reply stays discarded', () => {
    vi.useFakeTimers()
    const data = { mode: 'reply' as const, to: 'bob@example.org', subject: 'Re: Offer',
                   body: '\n\n> original', in_reply_to: '<offer@example.org>' }
    render(<ComposeDialog account={ACCOUNT} data={data} onClose={() => {}} onSent={() => {}} />)
    fireEvent.change(body(), { target: { value: 'Sure, I accept the offer at 40k.' } })
    act(() => { vi.advanceTimersByTime(2000) }) // autosave
    fireEvent.click(screen.getByTitle('Discard'))
    cleanup()
    render(<ComposeDialog account={ACCOUNT} data={data} onClose={() => {}} onSent={() => {}} />)
    expect(body().value).not.toContain('I accept the offer')
  })

  it("forwarding one message never resumes another message's forward draft", () => {
    vi.useFakeTimers()
    // Neither original has attachments, so forwardFrom is unset: the key is the message.
    const a = { mode: 'forward' as const, subject: 'Fwd: Invoice', original: 'inv1001@acme.example',
                body: '\n\n--- Forwarded ---\nInvoice #1001 for ACME' }
    render(<ComposeDialog account={ACCOUNT} data={a} onClose={() => {}} onSent={() => {}} />)
    fireEvent.change(toField(), { target: { value: 'accounting@acme.example' } })
    act(() => { vi.advanceTimersByTime(2000) })
    fireEvent.click(screen.getByLabelText('Close'))
    cleanup()
    const b = { mode: 'forward' as const, subject: 'Fwd: Invoice', original: 'inv2002@globex.example',
                body: '\n\n--- Forwarded ---\nInvoice #2002 for Globex' }
    render(<ComposeDialog account={ACCOUNT} data={b} onClose={() => {}} onSent={() => {}} />)
    expect(body().value).toContain('#2002')
    expect(toField().value).not.toBe('accounting@acme.example')
  })

  it("Send waits while the original's attachments are still downloading", async () => {
    m.attachments.mockResolvedValue([{ index: 2, filename: 'contract.pdf', content_type: 'application/pdf',
                                       size: 4, inline: false, content_id: null } as unknown as api.Attachment])
    vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {}))) // download still running
    render(<ComposeDialog account={ACCOUNT} onClose={() => {}} onSent={() => {}}
                          data={{ mode: 'forward', subject: 'Fwd: Contract', body: 'fwd', forwardFrom: 'orig@x' }} />)
    fireEvent.change(toField(), { target: { value: 'lawyer@example.org' } })
    await act(async () => {})
    const button = document.querySelector('.compose-send') as HTMLButtonElement
    expect(button.disabled).toBe(true)
    expect(button.textContent).toBe('Attaching…')
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Enter', ctrlKey: true })
    await act(async () => {})
    expect(m.send).not.toHaveBeenCalled()
  })

  it('an attached email is forwarded once, without the files inside it', async () => {
    m.attachments.mockResolvedValue([
      { index: 2, filename: 'contract.eml', content_type: 'message/rfc822', size: 9, inline: false,
        content_id: null, nested: false },
      { index: 5, filename: 'contract.pdf', content_type: 'application/pdf', size: 4, inline: false,
        content_id: null, nested: true },
    ])
    vi.stubGlobal('fetch', vi.fn(async () => new Response('data', { status: 200 })))
    render(<ComposeDialog account={ACCOUNT} onClose={() => {}} onSent={() => {}}
                          data={{ mode: 'forward', subject: 'Fwd: Contract', body: 'fwd', forwardFrom: 'orig@x' }} />)
    fireEvent.change(toField(), { target: { value: 'lawyer@example.org' } })
    await waitFor(() => expect((document.querySelector('.compose-send') as HTMLButtonElement).disabled).toBe(false))
    fireEvent.click(screen.getByText('Send'))
    await waitFor(() => expect(m.send).toHaveBeenCalled())
    expect(m.send.mock.calls[0][2].map(f => f.name)).toEqual(['contract.eml'])
  })

  it('an attachment that failed to download is not silently left out of a forward', async () => {
    m.attachments.mockResolvedValue([{ index: 2, filename: 'contract.pdf', content_type: 'application/pdf',
                                       size: 4, inline: false, content_id: null } as unknown as api.Attachment])
    vi.stubGlobal('fetch', vi.fn(async () => new Response('busy', { status: 503 })))
    render(<ComposeDialog account={ACCOUNT} onClose={() => {}} onSent={() => {}}
                          data={{ mode: 'forward', subject: 'Fwd: Contract', body: 'fwd', forwardFrom: 'orig@x' }} />)
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('contract.pdf')
    fireEvent.change(toField(), { target: { value: 'lawyer@example.org' } })
    fireEvent.click(screen.getByText('Send'))
    await act(async () => {})
    // Still said after pressing Send, which clears the send error.
    expect(screen.getByRole('alert').textContent).toContain('contract.pdf')
  })
})

// --- Reply / reply all / forward built by App ------------------------------------------------

const addr = (email: string, name = '') => ({ name, email })
function message(over: Partial<Message>): Message {
  return {
    id: 'c@example.org', sender: addr('bob@example.org', 'Bob'), to_list: [addr(ME)], cc_list: [],
    reply_to_list: [], from: 'Bob <bob@example.org>', to: ME, cc: '', reply_to: '',
    date: 'Mon, 7 Dec 2026 10:00:00 +0000', timestamp: 1796637600, subject: 'Q4 plan', tags: [],
    body_html: '', body_text: 'Plain text body', has_attachment: false, ...over,
  }
}

async function openThread(messages: Message[]) {
  const detail: ThreadDetail = { thread_id: '0000000000000001', subject: messages[0].subject, tags: [], messages }
  m.listAccounts.mockResolvedValue([ACCOUNT])
  m.serverConfig.mockResolvedValue({ version: 'x', auth_enabled: false, translation: { enabled: false, host: null }, sync_interval: 60 })
  m.getPreferences.mockResolvedValue({ conversation_view: true, page_size: 50 } as api.Preferences)
  m.allowedImages.mockResolvedValue({ domains: [], senders: [] })
  m.sidebar.mockResolvedValue({ views: [], folders: [], labels: [] } as unknown as api.Sidebar)
  m.snippets.mockResolvedValue({})
  m.act.mockResolvedValue({ ok: true, messages: 0, skipped: 0 })
  m.listThreads.mockResolvedValue({
    threads: [{ thread_id: detail.thread_id, subject: detail.subject, authors: 'Bob', date_relative: 'Today',
                timestamp: 0, matched: messages.length, total: messages.length, tags: [] }],
    total: 1, total_is_exact: true, page: 0, page_size: 50, ignored: [],
  })
  m.getThread.mockResolvedValue(detail)
  render(<App onSignedOut={() => {}} />)
  const row = await waitFor(() => {
    const r = document.querySelector('.thread-row')
    if (!r) throw new Error('no thread row yet')
    return r
  })
  fireEvent.click(row)
  await screen.findAllByText(/^Reply$/)
}

async function click(label: RegExp) {
  const buttons = await screen.findAllByText(label)
  fireEvent.click(buttons[buttons.length - 1])
  await screen.findByRole('dialog')
}

describe('Reply and forward', () => {
  it('a plain-text reply quotes the original and threads to it', async () => {
    await openThread([message({})])
    await click(/^Reply$/)
    expect(body().value).toContain('> Plain text body')
    expect(toField().value).toBe('bob@example.org')
  })

  it('replying to a message you sent addresses its recipients, not yourself', async () => {
    await openThread([message({ sender: addr(ME, 'Ada'), from: `Ada <${ME}>`,
                                to_list: [addr('bob@example.org', 'Bob')], to: 'Bob <bob@example.org>' })])
    await click(/^Reply$/)
    expect(toField().value).toContain('bob@example.org')
    expect(toField().value).not.toContain(ME)
  })

  it('reply keeps every Reply-To address', async () => {
    await openThread([message({ reply_to_list: [addr('sales@acme.example'), addr('legal@acme.example')],
                                reply_to: 'sales@acme.example, legal@acme.example' })])
    await click(/^Reply$/)
    expect(toField().value).toContain('sales@acme.example')
    expect(toField().value).toContain('legal@acme.example')
  })

  it('a reply carries the References chain, not only the parent', async () => {
    await openThread([
      message({ id: 'a@example.org', subject: 'Q4 plan', timestamp: 1 }),
      message({ id: 'b@example.org', subject: 'Re: Q4 plan', timestamp: 2, sender: addr(ME), from: ME }),
      message({ id: 'c@example.org', subject: 'Re: Q4 plan', timestamp: 3 }),
    ])
    m.replyReferences.mockResolvedValue('<a@example.org> <b@example.org> <c@example.org>')
    await click(/^Reply$/)
    expect(m.replyReferences).toHaveBeenCalledWith('ada', 'c@example.org')
    fireEvent.click(screen.getByText('Send'))
    await waitFor(() => expect(m.send).toHaveBeenCalled())
    const sent = m.send.mock.calls[0][1]
    expect(sent.in_reply_to).toBe('<c@example.org>')
    expect(sent.references).toBe('<a@example.org> <b@example.org> <c@example.org>')
  })
})

describe('Suggested recipients', () => {
  it('quote display names that hold commas, an @ or brackets', async () => {
    const { withSuggestion } = await import('./AddressInput')
    expect(withSuggestion('', { name: 'Doe, John', address: 'j@x.org' })).toBe('"Doe, John" <j@x.org>, ')
    expect(withSuggestion('', { name: 'bob@x.com', address: 'bob@x.com' })).toBe('"bob@x.com" <bob@x.com>, ')
    expect(withSuggestion('', { name: 'Bob [Sales]', address: 'b@x.org' })).toBe('"Bob [Sales]" <b@x.org>, ')
    expect(withSuggestion('', { name: 'Ada Lovelace', address: 'ada@x.org' })).toBe('Ada Lovelace <ada@x.org>, ')
  })
})

// --- one dialog per opening (round-5 review) -------------------------------------------------

const barButton = (label: string) =>
  [...document.querySelectorAll('.msg-reply-btn')].find(b => b.textContent?.endsWith(label)) as HTMLButtonElement
const sendButton = () => document.querySelector('.compose-send') as HTMLButtonElement
const PDF = { index: 2, filename: 'contract.pdf', content_type: 'application/pdf', size: 4, inline: false,
              content_id: null, nested: false }

describe('One message at a time', () => {
  const dialogLabel = () => screen.getByRole('dialog').getAttribute('aria-label')
  const sleep = (ms: number) => act(async () => { await new Promise(r => setTimeout(r, ms)) })

  it('a reply asked for over an open forward leaves the forward as it is, and says why', async () => {
    m.attachments.mockResolvedValue([PDF])
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(() => {})))
    await openThread([message({ has_attachment: true })])
    fireEvent.click(barButton('Forward'))
    await screen.findByRole('dialog')
    fireEvent.change(toField(), { target: { value: 'lawyer@example.org' } })
    fireEvent.click(barButton('Reply'))  // the compose panel does not block the thread
    await act(async () => {})
    expect(document.querySelectorAll('[role="dialog"]').length).toBe(1)
    expect(dialogLabel()).toBe('Forward')
    expect(toField().value).toBe('lawyer@example.org')
    expect(sendButton().textContent).toBe('Attaching…')
    expect(await screen.findByText(/Send or close the message you are writing first/)).toBeTruthy()
  })

  it('a new message opened while Reply waits for References stays a new message', async () => {
    let resolve: (v: string) => void = () => {}
    await openThread([message({})])
    m.replyReferences.mockImplementation(() => new Promise(res => { resolve = res }))
    fireEvent.keyDown(document.body, { key: 'r' })
    fireEvent.keyDown(document.body, { key: 'c' })
    await screen.findByRole('dialog')
    fireEvent.change(toField(), { target: { value: 'carol@example.net' } })
    fireEvent.change(document.getElementById('compose-subject') as HTMLInputElement, { target: { value: 'Lunch?' } })
    await act(async () => { resolve('<c@example.org>') })
    expect(dialogLabel()).toBe('New message')
    fireEvent.click(screen.getByText('Send'))
    await waitFor(() => expect(m.send).toHaveBeenCalled())
    const sent = m.send.mock.calls[0][1]
    expect(sent.to).toEqual(['carol@example.net'])
    expect(sent.in_reply_to).toBeUndefined()
  })

  it('pressing r twice opens one reply', async () => {
    await openThread([message({})])
    fireEvent.keyDown(document.body, { key: 'r' })
    fireEvent.keyDown(document.body, { key: 'r' })
    await screen.findByRole('dialog')
    await act(async () => {})
    expect(document.querySelectorAll('[role="dialog"]').length).toBe(1)
    expect(dialogLabel()).toBe('Reply')
  })

  it('Compose pressed while a message is sending does not bring it back as a draft', async () => {
    let finish: (v: { message_id: string }) => void = () => {}
    m.send.mockImplementation(() => new Promise(res => { finish = res }))
    await openThread([message({})])
    const composeBtn = () => screen.getByText('Compose').closest('button') as HTMLButtonElement
    fireEvent.click(composeBtn())
    await screen.findByRole('dialog')
    fireEvent.change(toField(), { target: { value: 'carol@example.net' } })
    fireEvent.change(document.getElementById('compose-subject') as HTMLInputElement, { target: { value: 'Payment run' } })
    fireEvent.change(body(), { target: { value: 'Please pay invoice 42.' } })
    await sleep(1700)  // autosaved, as after any pause
    fireEvent.click(screen.getByText('Send'))
    await waitFor(() => expect(m.send).toHaveBeenCalled())
    fireEvent.click(composeBtn())  // refused: the message is still sending
    await act(async () => { finish({ message_id: '<x@example.com>' }) })
    await sleep(20)
    expect(document.querySelector('[role="dialog"]')).toBeNull()
    expect(localStorage.getItem('metomail-draft-ada') ?? '').not.toContain('invoice 42')
    fireEvent.click(composeBtn())
    await screen.findByRole('dialog')
    expect(body().value).not.toContain('invoice 42')
  }, 10_000)

  it('a closed reply opens again with what was typed', async () => {
    await openThread([message({})])
    fireEvent.click(barButton('Reply'))
    await screen.findByRole('dialog')
    fireEvent.change(body(), { target: { value: 'typed a moment ago' } })
    fireEvent.click(screen.getByLabelText('Close'))  // before the 1.5 s autosave
    fireEvent.click(barButton('Reply'))
    await screen.findByRole('dialog')
    expect(body().value).toBe('typed a moment ago')
  })
})

describe('Reply subjects', () => {
  it('lose the line breaks a sender hid in them', async () => {
    const { forwardSubject, replySubject } = await import('./util')
    expect(replySubject('Invoice Bcc: you')).toBe('Re: Invoice Bcc: you')
    expect(forwardSubject('a\u000bb\u0085c')).toBe('Fwd: a b c')
  })
})

describe('While a message is sending', () => {
  it('it cannot be closed or discarded, so how it went is shown', async () => {
    let fail: (e: Error) => void = () => {}
    m.send.mockImplementation(() => new Promise((_, reject) => { fail = reject }))
    render(<ComposeDialog account={ACCOUNT} onClose={() => {}} onSent={() => {}}
                          data={{ mode: 'compose', to: 'bob@example.org', subject: 'Contract' }} />)
    fireEvent.click(screen.getByText('Send'))
    await act(async () => {})
    expect((screen.getByLabelText('Close') as HTMLButtonElement).disabled).toBe(true)
    expect((screen.getByTitle('Discard') as HTMLButtonElement).disabled).toBe(true)
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })
    await act(async () => { fail(new Error('Could not send through smtp.example.com')) })
    expect(screen.getByRole('alert').textContent).toContain('Could not send')
    expect((screen.getByLabelText('Close') as HTMLButtonElement).disabled).toBe(false)
  })
})

describe('Threading headers', () => {
  it('are left out for a message whose id sending would refuse', async () => {
    const { usableMessageId } = await import('./util')
    expect(['1234@', '@abc', 'a b@c', 'notmuch-sha1-abc'].map(usableMessageId)).toEqual([false, false, false, false])
    expect(usableMessageId('c@example.org')).toBe(true)
    await openThread([message({ id: '1234@' })])
    fireEvent.click(barButton('Reply'))
    await screen.findByRole('dialog')
    fireEvent.click(screen.getByText('Send'))
    await waitFor(() => expect(m.send).toHaveBeenCalled())
    const sent = m.send.mock.calls[0][1]
    expect(sent.in_reply_to).toBeUndefined()
    expect(sent.references).toBeUndefined()
    expect(m.replyReferences).not.toHaveBeenCalled()
  })
})

// --- browser round with realistic mail (December 2026) ----------------------------------------

/** Pick files the way a browser does: input.files is live, and clearing the
 *  input (so the same file can be picked again) empties it. */
function pick(names: string[]) {
  const input = document.querySelector('input[type="file"]') as HTMLInputElement
  const picked = names.map(n => new File(['data'], n, { type: 'application/octet-stream' }))
  Object.defineProperty(input, 'files', { configurable: true, get: () => picked })
  Object.defineProperty(input, 'value', {
    configurable: true, get: () => '', set: (v: string) => { if (v === '') picked.length = 0 },
  })
  fireEvent.change(input)
}
const chips = () => [...document.querySelectorAll('.compose-file-name')].map(e => e.textContent)

describe('Attaching files', () => {
  it('keeps files picked after something was typed', () => {
    render(<ComposeDialog account={ACCOUNT} data={{ mode: 'compose' }} onClose={() => {}} onSent={() => {}} />)
    fireEvent.change(toField(), { target: { value: 'bob@example.org' } })
    fireEvent.change(body(), { target: { value: 'The report is attached.' } })
    pick(['report.pdf', 'notes.txt'])
    expect(chips()).toEqual(['report.pdf', 'notes.txt'])
    pick(['notes.txt'])
    expect(chips()).toEqual(['report.pdf', 'notes.txt', 'notes.txt'])
  })
})

describe('Pasted recipient lists', () => {
  const sendTo = async (value: string) => {
    render(<ComposeDialog account={ACCOUNT} onClose={() => {}} onSent={() => {}}
                          data={{ mode: 'compose', subject: 'Agenda' }} />)
    fireEvent.change(toField(), { target: { value } })
    fireEvent.click(screen.getByText('Send'))
    await act(async () => {})
  }

  it('split on semicolons, as Outlook copies them', async () => {
    await sendTo('"Doe, John" <john@acme.example>; Grace Hopper <grace@navy.example>;zoe@acme.example')
    expect(m.send.mock.calls[0][1].to).toEqual(
      ['"Doe, John" <john@acme.example>', 'Grace Hopper <grace@navy.example>', 'zoe@acme.example'])
  })

  it('split where a pasted line ended (the field turns line breaks into spaces)', async () => {
    await sendTo('Grace Hopper <grace@navy.example> "O\'Brien, Pat" <pat@acme.example> a@x.org b@y.org')
    expect(m.send.mock.calls[0][1].to).toEqual(
      ['Grace Hopper <grace@navy.example>', '"O\'Brien, Pat" <pat@acme.example>', 'a@x.org', 'b@y.org'])
  })

  it('an entry that is not one address is named here, not sent to the server', async () => {
    await sendTo('Grace Hopper grace@navy.example')
    expect(m.send).not.toHaveBeenCalled()
    expect(screen.getByRole('alert').textContent).toContain('Grace Hopper grace@navy.example')
  })
})

describe('A message being sent', () => {
  it('cannot be closed from its minimized bar either', async () => {
    m.send.mockReturnValue(new Promise(() => {}))
    const onClose = vi.fn()
    render(<ComposeDialog account={ACCOUNT} onClose={onClose} onSent={() => {}}
                          data={{ mode: 'compose', to: 'bob@example.org', subject: 'Contract' }} />)
    fireEvent.click(screen.getByText('Send'))
    await act(async () => {})
    fireEvent.click(screen.getByLabelText('Minimize'))
    fireEvent.click(screen.getByLabelText('Close'))
    expect(onClose).not.toHaveBeenCalled()
  })

  it('that lost its connection says it may have been sent', async () => {
    m.send.mockRejectedValue(new api.ApiError('Gateway Timeout', 504))
    render(<ComposeDialog account={ACCOUNT} onClose={() => {}} onSent={() => {}}
                          data={{ mode: 'compose', to: 'bob@example.org', subject: 'Contract' }} />)
    fireEvent.click(screen.getByText('Send'))
    await act(async () => {})
    expect(screen.getByRole('alert').textContent).toContain('may have been sent')
  })

  it('over 25 MB of attachments is refused before the upload', async () => {
    render(<ComposeDialog account={ACCOUNT} onClose={() => {}} onSent={() => {}}
                          data={{ mode: 'compose', to: 'bob@example.org', subject: 'Scans' }} />)
    const input = document.querySelector('input[type="file"]') as HTMLInputElement
    const big = new File(['x'], 'scans.zip')
    Object.defineProperty(big, 'size', { value: 26 * 1024 * 1024 })
    Object.defineProperty(input, 'files', { configurable: true, get: () => [big] })
    fireEvent.change(input)
    expect(chips()).toEqual(['scans.zip'])
    fireEvent.click(screen.getByText('Send'))
    await act(async () => {})
    expect(m.send).not.toHaveBeenCalled()
    expect(screen.getByRole('alert').textContent).toContain('25 MB')
  })
})

describe('Sending waits for the server', () => {
  it('past the 60 s other requests get', async () => {
    vi.useFakeTimers()
    let signal: AbortSignal | undefined
    vi.stubGlobal('fetch', vi.fn((_url: string, init: RequestInit) => {
      signal = init.signal ?? undefined
      return new Promise(() => {})
    }))
    const actual = await vi.importActual<typeof import('./api')>('./api')
    actual.send('ada', { to: ['b@x.org'], subject: 's', body: 'b' }, []).catch(() => {})
    await vi.advanceTimersByTimeAsync(5 * 60_000)
    expect(signal?.aborted).toBe(false)
  })
})

describe('Forwarding', () => {
  it('carries images shown inside the message (a pasted screenshot)', async () => {
    m.attachments.mockResolvedValue([
      { index: 4, filename: 'image001.png', content_type: 'image/png', size: 70, inline: true,
        content_id: 'image001.png@01DB', nested: false },
    ])
    vi.stubGlobal('fetch', vi.fn(async () => new Response('png', { status: 200 })))
    render(<ComposeDialog account={ACCOUNT} onClose={() => {}} onSent={() => {}}
                          data={{ mode: 'forward', subject: 'Fwd: Screenshot of the error', body: '[cid:image001.png@01DB]',
                                  forwardFrom: 'shot@motors.example' }} />)
    fireEvent.change(toField(), { target: { value: 'it@motors.example' } })
    await waitFor(() => expect(sendButton().disabled).toBe(false))
    fireEvent.click(screen.getByText('Send'))
    await waitFor(() => expect(m.send).toHaveBeenCalled())
    expect(m.send.mock.calls[0][2].map(f => f.name)).toEqual(['image001.png'])
  })
})

describe('A closed draft with files', () => {
  it('names the files to attach again when it is opened', () => {
    vi.useFakeTimers()
    render(<ComposeDialog account={ACCOUNT} data={{ mode: 'compose' }} onClose={() => {}} onSent={() => {}} />)
    pick(['contract.pdf'])
    fireEvent.change(body(), { target: { value: 'Signed copy attached.' } })
    act(() => { vi.advanceTimersByTime(2000) })
    fireEvent.click(screen.getByLabelText('Close'))
    cleanup()
    render(<ComposeDialog account={ACCOUNT} data={{ mode: 'compose' }} onClose={() => {}} onSent={() => {}} />)
    expect(body().value).toBe('Signed copy attached.')
    expect(screen.getByRole('alert').textContent).toContain('contract.pdf')
    pick(['contract.pdf'])
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('a file alone is worth keeping a draft for', () => {
    vi.useFakeTimers()
    render(<ComposeDialog account={ACCOUNT} data={{ mode: 'compose' }} onClose={() => {}} onSent={() => {}} />)
    pick(['scan.png'])
    act(() => { vi.advanceTimersByTime(2000) })
    fireEvent.click(screen.getByLabelText('Close'))
    cleanup()
    render(<ComposeDialog account={ACCOUNT} data={{ mode: 'compose' }} onClose={() => {}} onSent={() => {}} />)
    expect(screen.getByRole('alert').textContent).toContain('scan.png')
  })

  it("a forward's own files are fetched again, not listed", async () => {
    m.attachments.mockResolvedValue([PDF])
    vi.stubGlobal('fetch', vi.fn(async () => new Response('pdf', { status: 200 })))
    const data = { mode: 'forward' as const, subject: 'Fwd: Contract', body: 'fwd', forwardFrom: 'orig@x', original: 'orig@x' }
    render(<ComposeDialog account={ACCOUNT} data={data} onClose={() => {}} onSent={() => {}} />)
    await waitFor(() => expect(chips()).toEqual(['contract.pdf']))
    fireEvent.change(toField(), { target: { value: 'lawyer@example.org' } })
    fireEvent.click(screen.getByLabelText('Close'))
    cleanup()
    render(<ComposeDialog account={ACCOUNT} data={data} onClose={() => {}} onSent={() => {}} />)
    await waitFor(() => expect(chips()).toEqual(['contract.pdf']))
    expect(screen.queryByRole('alert')).toBeNull()
  })
})

describe('Signatures', () => {
  it('written with their own "-- " line get one separator', () => {
    for (const signature of ['-- \nDee', '--\nDee', ' -- \r\nDee']) {
      render(<ComposeDialog account={{ ...ACCOUNT, signature }} data={{ mode: 'compose' }}
                            onClose={() => {}} onSent={() => {}} />)
      expect(body().value.replace(/\r/g, '')).toBe('\n\n-- \nDee')
      cleanup()
      localStorage.clear()
    }
  })
})
