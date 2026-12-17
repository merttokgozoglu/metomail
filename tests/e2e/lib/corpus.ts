/** What each message in fixtures/corpus is, and what must hold when it is
 *  opened. The id is in its subject as "[cNN]". */
export interface CorpusCase {
  id: string
  what: string
  /** Messages in the conversation (default 1). */
  messages?: number
  /** Content wider than any screen (a 2,400px table, a log): it may scroll
   *  sideways inside its frame, but the app shell must not. */
  wide?: boolean
  /** Inline (cid:) images that must load. */
  images?: number
  /** Remote images: blocked, with the "Remote images are hidden" banner. */
  remote?: boolean
  /** Attachments listed under the message. */
  attachments?: number
  /** Text that must be rendered as such (charset handling). */
  text?: string
}

export const CORPUS: CorpusCase[] = [
  { id: 'c01', what: 'body height:100vh' },
  { id: 'c02', what: 'Mailchimp-style height:100% !important body table' },
  { id: 'c03', what: 'min-height:100% body and a min-height:100vh hero' },
  { id: 'c04', what: 'position:fixed header and footer' },
  { id: 'c05', what: 'table newsletter, cid logo, remote images', images: 1, remote: true },
  { id: 'c06', what: '3000x2000 inline image', images: 1 },
  { id: 'c07', what: '24-column 2400px table', wide: true },
  { id: 'c08', what: 'very long unbroken line (HTML)' },
  { id: 'c09', what: 'very long unbroken line (plain text)' },
  { id: 'c10', what: 'dark-mode email CSS' },
  { id: 'c11', what: 'cid inline images (multipart/related)', images: 2 },
  { id: 'c12', what: 'forwarded message/rfc822 attachment', attachments: 1 },
  { id: 'c13', what: 'plain text only' },
  { id: 'c14', what: 'quoted reply chain, five messages', messages: 5 },
  { id: 'c15', what: 'non-Latin scripts, RTL (UTF-8)', text: '你好，世界' },
  { id: 'c16', what: 'Japanese plain text (ISO-2022-JP)', text: 'こんにちは、世界' },
  { id: 'c17', what: 'simple HTML' },
  { id: 'c18', what: 'wide <pre> build log', wide: true },
  { id: 'c19', what: 'Outlook / Word generated HTML' },
  { id: 'c20', what: 'tall HTML digest (120 items)' },
  { id: 'c21', what: 'dark-mode CSS that only recolours text' },
]

/** Messages whose text must stay readable with the app in dark mode. */
export const DARK = ['c05', 'c10', 'c13', 'c17', 'c19', 'c21']
