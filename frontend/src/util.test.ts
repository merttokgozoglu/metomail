import { describe, expect, it } from 'vitest'
import { addressList, emailOf, formatDuration, formatSize, forwardSubject, nameOf, replySubject,
         shortRecipients, splitAddresses, timeLeft } from './util'

describe('addresses', () => {
  it('extracts addresses and names', () => {
    expect(emailOf('Ada Lovelace <Ada@Example.com>')).toBe('ada@example.com')
    expect(emailOf('bob@example.org')).toBe('bob@example.org')
    expect(nameOf('"Lovelace, Ada" <ada@example.com>')).toBe('Lovelace, Ada')
    expect(nameOf('bob@example.org')).toBe('bob')
  })

  it('splits lists without breaking quoted names', () => {
    expect(splitAddresses('"Doe, Jane" <jane@x.org>, bob@y.org')).toEqual(
      ['"Doe, Jane" <jane@x.org>', 'bob@y.org'])
    expect(addressList('A <a@x.org>, "B, C" <b@y.org>')).toEqual(['a@x.org', 'b@y.org'])
    expect(splitAddresses('')).toEqual([])
  })

  it('shortens long recipient lists', () => {
    expect(shortRecipients('a@x.org, b@x.org')).toBe('a, b')
    expect(shortRecipients('a@x.org, b@x.org, c@x.org, d@x.org')).toBe('a, b +2')
  })
})

describe('subjects', () => {
  it('does not stack reply prefixes, in any language', () => {
    expect(replySubject('Hello')).toBe('Re: Hello')
    expect(replySubject('Re: Hello')).toBe('Re: Hello')
    expect(replySubject('AW: Hallo')).toBe('AW: Hallo')
    expect(replySubject('YNT: Merhaba')).toBe('YNT: Merhaba')
  })

  it('does not stack forward prefixes', () => {
    expect(forwardSubject('Report')).toBe('Fwd: Report')
    expect(forwardSubject('Fw: Report')).toBe('Fw: Report')
    expect(forwardSubject('WG: Bericht')).toBe('WG: Bericht')
  })
})

describe('formatting', () => {
  it('formats sizes and durations', () => {
    expect(formatSize(512)).toBe('512 B')
    expect(formatSize(2048)).toBe('2.0 KB')
    expect(formatSize(5 * 1024 * 1024)).toBe('5.0 MB')
    expect(formatDuration(42)).toBe('42s')
    expect(formatDuration(125)).toBe('2m 5s')
    expect(formatDuration(7260)).toBe('2h 1m')
  })
})

describe('takeSetupCode', () => {
  it('takes the installer\'s code from the fragment once and clears it', async () => {
    const { takeSetupCode } = await import('./AuthGate')
    const replaced: string[] = []
    const history = { replaceState: (_d: null, _u: string, url: string) => { replaced.push(url) } }
    const loc = (hash: string) => ({ hash, pathname: '/', search: '?x=1' })
    expect(takeSetupCode(loc('#setup=Abc_123-xyzQRST'), history)).toBe('Abc_123-xyzQRST')
    expect(replaced).toEqual(['/?x=1'])
    expect(takeSetupCode(loc('#other=1&setup=Abc_123-xyzQRST'), history)).toBe('Abc_123-xyzQRST')
    expect(takeSetupCode(loc(''), history)).toBe('')
    expect(takeSetupCode(loc('#setup=<script>'), history)).toBe('')
    expect(takeSetupCode(loc('#setup=short'), history)).toBe('')
    expect(replaced).toHaveLength(2)
  })
})

describe('formatListDate', () => {
  const now = new Date(2026, 11, 7, 21, 30)          // local time: Mon 7 Dec 2026, 21:30
  const at = (...a: [number, number, number, number, number]) => new Date(...a).getTime() / 1000
  it('uses the reader\'s own clock and calendar', async () => {
    const { formatListDate } = await import('./util')
    expect(formatListDate(at(2026, 11, 7, 18, 4), now, 'en-GB')).toBe('18:04')
    expect(formatListDate(at(2026, 11, 6, 23, 59), now, 'en-GB')).toBe('Yest. 23:59')
    expect(formatListDate(at(2026, 11, 3, 8, 4), now, 'en-GB')).toBe('Thu 08:04')
    expect(formatListDate(at(2026, 0, 31, 8, 4), now, 'en-GB')).toBe('31 Jan')
    expect(formatListDate(at(2025, 11, 1, 8, 4), now, 'en-GB')).toBe('1 Dec 2025')
    expect(formatListDate(0, now)).toBe('')
  })
})

describe('undoFor', () => {
  const folders = { topology: 'folders', roles: { inbox: 'INBOX', archive: 'Archive', sent: 'Sent', trash: 'Trash', spam: 'Junk' } }
  const gmail = { topology: 'allmail', roles: { inbox: 'INBOX', all: '[Gmail]/All Mail', trash: '[Gmail]/Trash' } }
  it('puts messages back where they were taken from', async () => {
    const { undoFor } = await import('./App')
    expect(undoFor('trash', 'archive', undefined, folders)).toEqual({ action: 'move', folder: 'Archive', source: 'trash' })
    expect(undoFor('trash', 'sent', undefined, folders)).toEqual({ action: 'move', folder: 'Sent', source: 'trash' })
    expect(undoFor('spam', 'folder:Projects', undefined, folders)).toEqual({ action: 'move', folder: 'Projects', source: 'spam' })
    expect(undoFor('move', 'archive', 'Projects', folders)).toEqual({ action: 'move', folder: 'Archive', source: 'folder:Projects' })
    expect(undoFor('move', 'inbox', 'Projects', folders)).toEqual({ action: 'inbox', source: 'folder:Projects' })
    expect(undoFor('archive', 'inbox', undefined, folders)).toEqual({ action: 'inbox', source: 'archive' })
    // Unknown origin (search) and Gmail: as before.
    expect(undoFor('trash', null, undefined, folders)).toEqual({ action: 'inbox', source: 'trash' })
    expect(undoFor('trash', 'archive', undefined, gmail)).toEqual({ action: 'inbox', source: 'trash' })
    expect(undoFor('delete_forever', 'trash', undefined, folders)).toBeNull()
  })
})

describe('undoFromOrigins', () => {
  it('puts each message back in the folder the server took it from', async () => {
    const { undoFromOrigins } = await import('./App')
    const origins = [
      { folder: 'INBOX', role: 'inbox', message_ids: ['a'] },
      { folder: 'Archive', role: 'archive', message_ids: ['b'] },
      { folder: 'Projects', role: null, message_ids: ['c', 'd'] },
    ]
    expect(undoFromOrigins('trash', undefined, origins)).toEqual([
      { action: 'inbox', source: 'trash', message_ids: ['a'] },
      { action: 'move', folder: 'Archive', source: 'trash', message_ids: ['b'] },
      { action: 'move', folder: 'Projects', source: 'trash', message_ids: ['c', 'd'] },
    ])
    expect(undoFromOrigins('move', 'Later', [origins[2]])).toEqual([
      { action: 'move', folder: 'Projects', source: 'folder:Later', message_ids: ['c', 'd'] },
    ])
  })
  it('splits large undos into batches the API accepts, and skips non-moves', async () => {
    const { undoFromOrigins } = await import('./App')
    const ids = Array.from({ length: 2500 }, (_, i) => `m${i}`)
    const steps = undoFromOrigins('archive', undefined, [{ folder: 'INBOX', role: 'inbox', message_ids: ids }])
    expect(steps?.map(s => s.message_ids.length)).toEqual([1000, 1000, 500])
    expect(undoFromOrigins('read', undefined, [{ folder: 'INBOX', role: 'inbox', message_ids: ['a'] }])).toBeNull()
    expect(undoFromOrigins('trash', undefined, [])).toBeNull()
  })
})

describe('linkify', () => {
  it('links http(s) and mailto, leaves the sentence its punctuation, and nothing else', async () => {
    const { linkify } = await import('./util')
    expect(linkify('See https://example.org/a?b=1. Thanks')).toEqual(
      ['See ', { href: 'https://example.org/a?b=1', text: 'https://example.org/a?b=1' }, '. Thanks'])
    expect(linkify('(mailto:ada@example.org)')).toEqual(
      ['(', { href: 'mailto:ada@example.org', text: 'mailto:ada@example.org' }, ')'])
    expect(linkify('https://en.wikipedia.org/wiki/Ada_(name), ok')[0]).toEqual(
      { href: 'https://en.wikipedia.org/wiki/Ada_(name)', text: 'https://en.wikipedia.org/wiki/Ada_(name)' })
    expect(linkify('javascript:alert(1) and data:text/html,x')).toEqual(['javascript:alert(1) and data:text/html,x'])
    expect(linkify('no links here')).toEqual(['no links here'])
    expect(linkify('a http://x.test b https://y.test')).toHaveLength(4)
  })
})

describe('time left', () => {
  it('is no more precise than an estimate is', () => {
    expect([4, 12, 21, 54, 55, 89, 100, 1700, 9000, 200000].map(timeLeft)).toEqual(
      ['a few seconds left', 'about 10 seconds left', 'about 20 seconds left', 'about 55 seconds left',
       'about 1 min left', 'about 1 min left', 'about 2 min left', 'about 28 min left', 'about 3 h left', 'about 2 days left'])
  })
})
