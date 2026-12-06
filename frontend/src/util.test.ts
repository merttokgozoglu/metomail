import { describe, expect, it } from 'vitest'
import { addressList, emailOf, formatDuration, formatSize, forwardSubject, nameOf, replySubject,
         shortRecipients, splitAddresses } from './util'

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
