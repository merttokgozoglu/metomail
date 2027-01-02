// Typed client for the metomail HTTP API.

export type Security = 'ssl' | 'starttls' | 'none'

export interface Server {
  host: string
  port: number
  security: Security
  username: string
}

export interface SyncStatus {
  state: 'idle' | 'syncing' | 'error'
  phase: string
  folder: string
  pulled: number
  remote_total: number
  elapsed_seconds: number
  last_success: number
  error: string
  error_kind: string
  rate_limited: boolean
  pending: number
  /** Which step of how many is running; 0 when the sync is not made of steps (a local archive's). */
  step: number
  steps: number
  /** Null while nothing tells, as in the first sync of an account. */
  percent: number | null
  /** What `percent` and `eta_seconds` are about: the whole sync, or only its
   *  running step, or the folder that a first download is in. */
  percent_of: '' | 'sync' | 'step' | 'folder'
  eta_seconds: number | null
  /** What the step has done, of how many: changes, or messages of the folder. */
  done: number
  total: number
  /** New messages coming down from the folder: so many at least. */
  downloading: number
  /** Seconds until a wait that the server asked for ends. */
  resumes_in: number
  /** Folders that do not sync, when each last did (0: never), and whether it is because the server's was
   *  deleted and made again. Absent from an older server. */
  behind?: { folder: string; since: number; anew?: boolean }[]
}

export interface Account {
  id: string
  email: string
  name: string
  /** null for a local archive, which has no server. */
  imap: Server | null
  smtp: Server | null
  provider: string
  topology: 'folders' | 'allmail'
  /** Each role's folder as the server spells it. */
  roles: Record<string, string>
  /** The same folders by the name to move mail to (and to show). */
  role_folders?: Record<string, string>
  separator: string
  gmail_labels: boolean
  signature: string
  sync_enabled: boolean
  save_sent: boolean
  auth: 'password' | 'oauth'
  /** 'local': a local archive, filled by importing exports and backups. */
  kind: 'imap' | 'local'
  created: number
  status: SyncStatus
  /** Messages the mail server refused to take, kept in the data directory. */
  unfiled?: number
}

export interface Thread {
  thread_id: string
  message_id?: string
  subject: string
  authors: string
  date_relative: string
  timestamp: number
  matched: number
  total: number
  tags: string[]
  /** The attached documents that the search found it by: some names, how many
   *  there are, and the messages they came with. */
  found_in?: { names: string[]; total: number; messages: string[] } | null
}

export interface ThreadPage {
  threads: Thread[]
  total: number
  total_is_exact: boolean
  page: number
  page_size: number
  truncated?: boolean
  ignored: string[]
  /** There while the search can miss something, as not all attached documents
   *  have been read: messages to go (0: not known yet), of how many, and why
   *  the reading has stopped, or ''. */
  unsearched?: { left: number; total: number; stopped: string }
  /** The search has words that are in too many attached documents: it was not looked for in them. */
  too_common?: boolean
  /** New mail is just being looked through for documents. */
  looking?: boolean
}

/** How far the reading of an account's attached documents is, and how many had text. */
export interface Documents {
  searched: boolean
  /** Why none can be read on this server, or ''. */
  unreadable: string
  unsearched: ThreadPage['unsearched'] | null
  text?: number
  scanned?: number
  locked?: number
  old?: number
  toolong?: number
  failed?: number
}

export interface CalendarEvent {
  summary: string
  start?: string
  end?: string
  all_day?: boolean
  location?: string
  description?: string
  status?: string
  timezone?: string
  organizer?: string
}

export interface Address {
  name: string
  email: string
}

export interface Message {
  id: string
  sender: Address
  to_list: Address[]
  cc_list: Address[]
  reply_to_list: Address[]
  from: string
  to: string
  cc: string
  reply_to: string
  date: string
  timestamp: number
  subject: string
  tags: string[]
  body_html: string
  body_text: string
  has_attachment: boolean
  calendar_events?: CalendarEvent[]
}

export interface ThreadDetail {
  thread_id: string
  subject: string
  tags: string[]
  messages: Message[]
}

export interface SidebarView {
  key: string
  label: string
  icon: string
  query: string
  count: number
  more: boolean
}

export interface SidebarFolder {
  name: string
  display: string
  query: string
  unread: number
}

export interface SidebarLabel {
  name: string
  query: string
  unread: number
  visibility: 'show' | 'hide' | 'unread'
  message_visibility: 'show' | 'hide'
}

export interface Sidebar {
  views: SidebarView[]
  folders: SidebarFolder[]
  labels: SidebarLabel[]
}

export interface Attachment {
  index: number
  filename: string
  content_type: string
  size: number
  inline: boolean
  content_id: string | null
  /** Inside an email attached to this one (the .eml already carries it). */
  nested?: boolean
}

export interface AuthStatus {
  auth_required: boolean
  authenticated: boolean
  setup_required: boolean
  csrf_token: string | null
}

export interface ServerConfig {
  version: string
  auth_enabled: boolean
  translation: { enabled: boolean; host: string | null }
  sync_interval: number
  /** What an agent token may send: people an hour (0: agents never send) and per message. */
  agents?: { recipients_per_hour: number; max_recipients: number }
}

export interface TranslateRule {
  from: string
  to: string
}

export interface Preferences {
  conversation_view: boolean
  theme: 'auto' | 'light' | 'dark'
  page_size: number
  translation_enabled: boolean
  translation_target: string
  auto_translate: TranslateRule[]
}

export interface ImagePolicy {
  groups: Record<string, boolean>
  group_info: Record<string, { label: string; domains: string[] }>
  domains: string[]
  senders: string[]
}

export interface AllowedImages {
  domains: string[]
  senders: string[]
}

export interface Suggestion {
  provider: string
  provider_name: string
  note: string
  supported: boolean
  known: boolean
  imap: Server
  smtp: Server
}

export interface ProbeResult {
  provider: string
  topology: 'folders' | 'allmail'
  separator: string
  roles: Record<string, string>
  gmail_labels: boolean
  folders: { name: string; display: string; role: string | null }[]
  unresolved: string[]
  smtp_ok?: boolean
}

export type Action =
  | 'archive' | 'inbox' | 'trash' | 'spam' | 'not_spam' | 'delete_forever'
  | 'read' | 'unread' | 'star' | 'unstar' | 'move'

export interface Selection {
  thread_ids?: string[]
  message_ids?: string[]
  query?: string
}

export class ApiError extends Error {
  status: number
  kind: string
  constructor(message: string, status: number, kind = '') {
    super(message)
    this.status = status
    this.kind = kind
  }
}

const TIMEOUT = 60_000
// Sending: giving up never stops the server, which may deliver the message
// after the page said it failed (and Send again delivers it twice). The
// server allows an SMTP server 10 minutes to take a message, and the upload
// of 25 MB in attachments its own time.
const SEND_TIMEOUT = 30 * 60_000
let csrfToken: string | null = null
let onUnauthorized: (() => void) | null = null

export function setCsrfToken(token: string | null) {
  csrfToken = token
}

export function setUnauthorizedHandler(handler: () => void) {
  onUnauthorized = handler
}

async function request<T>(method: string, path: string, body?: unknown, timeout = TIMEOUT): Promise<T> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeout)
  const headers: Record<string, string> = {}
  let payload: BodyInit | undefined
  if (body instanceof FormData) {
    payload = body
  } else if (body !== undefined) {
    headers['Content-Type'] = 'application/json'
    payload = JSON.stringify(body)
  }
  if (method !== 'GET' && csrfToken) headers['X-CSRF-Token'] = csrfToken
  let res: Response
  try {
    res = await fetch(`/api${path}`, { method, headers, body: payload, signal: controller.signal,
                                      credentials: 'same-origin' })
  } catch {
    throw new ApiError(controller.signal.aborted ? 'The server took too long to answer'
                                                 : 'Cannot reach the metomail server', 0, 'network')
  } finally {
    clearTimeout(timer)
  }
  if (res.status === 401 && !path.startsWith('/auth/')) {
    onUnauthorized?.()
  }
  if (!res.ok) {
    let message = res.statusText
    let kind = ''
    try {
      const data = await res.json()
      const detail = data.detail
      if (typeof detail === 'string') message = detail
      else if (detail && typeof detail === 'object') {
        message = detail.message ?? message
        kind = detail.kind ?? ''
      }
    } catch { /* not JSON */ }
    // HTTP/2 has no status text: a proxy's error page left the message empty.
    throw new ApiError(message || `Request failed (HTTP ${res.status})`, res.status, kind)
  }
  const type = res.headers.get('content-type') || ''
  return (type.includes('application/json') ? res.json() : res.text()) as Promise<T>
}

const get = <T>(path: string) => request<T>('GET', path)
const post = <T>(path: string, body?: unknown) => request<T>('POST', path, body ?? {})
const acct = (id: string) => `/accounts/${encodeURIComponent(id)}`

// --- auth -----------------------------------------------------------------

export async function authStatus(): Promise<AuthStatus> {
  const s = await get<AuthStatus>('/auth/status')
  if (s.csrf_token) setCsrfToken(s.csrf_token)
  return s
}

export async function setup(token: string, password: string): Promise<void> {
  const r = await post<{ csrf_token: string }>('/auth/setup', { token, password })
  setCsrfToken(r.csrf_token)
}

export async function login(password: string): Promise<void> {
  const r = await post<{ csrf_token: string }>('/auth/login', { password })
  setCsrfToken(r.csrf_token)
}

export async function logout(): Promise<void> {
  await post('/auth/logout')
  setCsrfToken(null)
}

export async function changePassword(current: string, next: string): Promise<void> {
  const r = await post<{ csrf_token: string }>('/auth/password', { current, new: next })
  setCsrfToken(r.csrf_token)
}

export const serverConfig = () => get<ServerConfig>('/config')

// --- accounts ---------------------------------------------------------------

export const listAccounts = () => get<{ accounts: Account[] }>('/accounts').then(r => r.accounts)
export const detectAccount = (email: string) => post<Suggestion>('/accounts/detect', { email })

export interface AccountInput {
  email: string
  name?: string
  imap: Server
  smtp?: Server | null
  password: string
  smtp_password?: string | null
}

export const testAccount = (input: AccountInput) => post<ProbeResult>('/accounts/test', input)
export const createAccount = (input: AccountInput) => post<Account>('/accounts', input)

export interface AccountUpdate {
  name?: string
  signature?: string
  sync_enabled?: boolean
  save_sent?: boolean
  imap?: Server
  smtp?: Server
  /** Stop sending from this account (removes its SMTP server and password). */
  smtp_off?: boolean
  password?: string
  smtp_password?: string
}

// --- Google sign-in (OAuth) --------------------------------------------------

export interface OAuthClientConfig {
  configured: boolean
  client_id: string
  source: 'env' | 'file' | null
  docs: string
}

export interface OAuthStart {
  url: string
  /** redirect: Google sends the browser back here; paste: the person pastes the address. */
  mode: 'redirect' | 'paste'
  redirect_uri: string
}

export const googleConfig = () => get<{ google: OAuthClientConfig }>('/oauth').then(r => r.google)
export const saveGoogleClient = (clientId: string, clientSecret: string) =>
  request<OAuthClientConfig>('PUT', '/oauth/google/client', { client_id: clientId, client_secret: clientSecret })
export const removeGoogleClient = () => request<OAuthClientConfig>('DELETE', '/oauth/google/client')
export const startGoogleSignIn = (input: { email?: string; name?: string; account_id?: string }) =>
  post<OAuthStart>('/oauth/google/start', input)
export const completeGoogleSignIn = (url: string) =>
  post<{ account: Account; created: boolean }>('/oauth/google/complete', { url })

/** The address Google sent the browser back to, if this page load is one. */
export function googleReturn(location: { search: string; href: string }): string | null {
  const params = new URLSearchParams(location.search)
  return params.get('state') && (params.get('code') || params.get('error')) ? location.href : null
}

export const updateAccount = (id: string, update: AccountUpdate) =>
  request<Account>('PATCH', acct(id), update)
export const deleteAccount = (id: string, deleteMail: boolean) =>
  request<{ ok: boolean; kept?: string | null }>('DELETE', `${acct(id)}?delete_mail=${deleteMail}`)
export const createLocalAccount = (email: string, name: string) =>
  post<Account>('/accounts/local', { email, name })

// --- importing exports and backups ----------------------------------------------

export type ImportKind = 'tuta' | 'maildir'

export interface ImportSourceFolder {
  label: string
  role: string | null
  folder: string | null
  messages: number
}

export interface ImportSource {
  name: string
  /** null: neither .eml files nor Maildir folders were found in it. */
  kind: ImportKind | null
  messages: number
  /** Where in it the mailbox was found; '' for the folder itself. */
  inside?: string
  folders: ImportSourceFolder[]
  /** What will not be read (links, folders nested too deep, no permission). */
  notes?: string[]
  /** Whether every folder that may hold mail can be read. */
  complete?: boolean
  /** Why there is nothing to import. */
  error?: string
}

/** The running or last import into an account, by the server or the command line. */
export interface ImportReport {
  state: 'idle' | 'running' | 'done' | 'stopped' | 'error' | 'interrupted'
  source?: string
  kind?: ImportKind
  total?: number
  done?: number
  imported?: number
  duplicates?: number
  /** Of those, how many the account no longer has. */
  gone?: number
  skipped?: number
  /** Files without permission to read, or that could not be stored. */
  unreadable?: number
  failed?: number
  unsettled?: number
  /** The messages wait in the account's queue for upload (IMAP accounts). */
  queued?: boolean
  folders?: Record<string, number>
  errors?: string[]
  error?: string
  /** Everything in the source is in the account, or on its way to the server. */
  whole?: boolean
  /** When it ended, in seconds since 1970. */
  finished?: number
  /** Imported messages still waiting for upload, of this import or an earlier one. */
  uploading?: number
  /** Why they wait: what the mail server said last. */
  waiting?: string
  /** Imported messages the mail server refused for good. */
  refused?: number
}

export const importSources = () =>
  get<{ directory: string; sources: ImportSource[] }>('/import/sources')
export const importStatus = (account: string) => get<ImportReport>(`${acct(account)}/import`)
export const startImport = (account: string, source: string) =>
  post<ImportReport>(`${acct(account)}/import`, { source })
export const stopImport = (account: string) =>
  request<{ ok: boolean }>('DELETE', `${acct(account)}/import`)
export const syncAccount = (id: string) => post(`${acct(id)}/sync`)

export function subscribeSync(onStatus: (s: Record<string, SyncStatus>) => void): () => void {
  let source: EventSource | null = null
  let closed = false
  let retry: ReturnType<typeof setTimeout> | null = null
  const open = () => {
    source = new EventSource('/api/sync/stream')
    source.addEventListener('sync', e => onStatus(JSON.parse((e as MessageEvent).data)))
    source.onerror = () => {
      source?.close()
      if (!closed) retry = setTimeout(open, 5000)
    }
  }
  open()
  return () => {
    closed = true
    if (retry) clearTimeout(retry)
    source?.close()
  }
}

// --- mail --------------------------------------------------------------------

export function listThreads(account: string, q: string, page: number, pageSize: number,
                            conversation: boolean): Promise<ThreadPage> {
  const params = new URLSearchParams({ q, page: String(page), page_size: String(pageSize),
                                       conversation: String(conversation) })
  return get(`${acct(account)}/threads?${params}`)
}

export const snippets = (account: string, ids: string[]) =>
  ids.length ? get<Record<string, string>>(`${acct(account)}/snippets?ids=${ids.join(',')}`)
             : Promise.resolve({})

export const getThread = (account: string, threadId: string) =>
  get<ThreadDetail>(`${acct(account)}/threads/${threadId}`)

export const getMessage = (account: string, messageId: string) =>
  get<ThreadDetail>(`${acct(account)}/message?id=${encodeURIComponent(messageId)}`)

export const sidebar = (account: string) => get<Sidebar>(`${acct(account)}/sidebar`)

export const documents = (account: string) => get<Documents>(`${acct(account)}/documents`)

export const addresses = (account: string, q: string) =>
  get<{ addresses: { name: string; address: string }[] }>(
    `${acct(account)}/addresses?q=${encodeURIComponent(q)}`).then(r => r.addresses)

/** The References header for a reply: the message's own chain and its id. */
export const replyReferences = (account: string, messageId: string) =>
  get<{ references: string }>(`${acct(account)}/message/references?id=${encodeURIComponent(messageId)}`)
    .then(r => r.references)

/** A draft saved in the account's Drafts folder (by an agent, or another
 *  mail program), as fields to continue it with. */
export interface ServerDraft {
  id: string
  to: string[]
  cc: string[]
  bcc: string[]
  subject: string
  /** Plain text. */
  body: string
  in_reply_to: string | null
  references: string | null
  /** Its files are fetched and attached again, as a forward's are. */
  has_attachment: boolean
  /** The view to move it to Trash from: "drafts", or "folder:<name>". */
  source: string
}

/** 404 when the message is not a draft, or one already in Trash. */
export const getDraft = (account: string, messageId: string) =>
  get<ServerDraft>(`${acct(account)}/draft?id=${encodeURIComponent(messageId)}`)

export const attachments = (account: string, messageId: string) =>
  get<Attachment[]>(`${acct(account)}/message/attachments?id=${encodeURIComponent(messageId)}`)

export const attachmentUrl = (account: string, messageId: string, index: number) =>
  `/api${acct(account)}/message/part?id=${encodeURIComponent(messageId)}&index=${index}`

export const rawMessageUrl = (account: string, messageId: string) =>
  `/api${acct(account)}/message/raw?id=${encodeURIComponent(messageId)}`

/** `source` is the view the action was taken in ("inbox", "archive", "sent",
 * "drafts", "spam", "trash" or "folder:<name>"); only copies there move. */
/** The folder a moved message was taken from (folder accounts), for an exact undo. */
export interface Origin { folder: string; role: string | null; message_ids: string[] }
/** `skipped`: more than one copy, or other mail with that ID; `unnamed`: the ID cannot be searched for. */
export interface ActOutcome { ok: boolean; messages: number; skipped: number; unnamed?: number; origins?: Origin[] }

export const act = (account: string, action: Action, selection: Selection, folder?: string,
                    source?: string | null) =>
  post<ActOutcome>(`${acct(account)}/actions`, { action, folder, source: source ?? null, ...selection })

export const applyLabels = (account: string, selection: Selection, add: string[], remove: string[]) =>
  post(`${acct(account)}/labels/apply`, { ...selection, add, remove })

export const setLabelSetting = (account: string, name: string, key: string, value: string) =>
  post(`${acct(account)}/labels/settings`, { name, key, value })

export const renameLabel = (account: string, name: string, newName: string) =>
  post(`${acct(account)}/labels/rename`, { name, new_name: newName })

export const deleteLabel = (account: string, name: string) =>
  post(`${acct(account)}/labels/delete`, { name })

export interface Outgoing {
  to: string[]
  cc?: string[]
  bcc?: string[]
  subject: string
  body: string
  in_reply_to?: string
  references?: string
}

/** ``refused``: recipients the server turned down while taking the rest. */
export interface SendResult { message_id: string; refused?: string[] }

export function send(account: string, data: Outgoing, files: File[]): Promise<SendResult> {
  const form = new FormData()
  form.append('data', JSON.stringify(data))
  for (const f of files) form.append('attachments', f)
  return request<SendResult>('POST', `${acct(account)}/send`, form, SEND_TIMEOUT)
}

export const translate = (body: { html?: string; text?: string; target: string }) =>
  post<{ translated: string; detected_language: string; target: string }>('/translate', body)

// --- settings ----------------------------------------------------------------

export const getPreferences = () => get<Preferences>('/preferences')
export const setPreferences = (p: Partial<Preferences>) => post<Preferences>('/preferences', p)
export const getImagePolicy = () => get<ImagePolicy>('/image-policy')
export const allowedImages = () => get<AllowedImages>('/image-policy/allowed')

export interface ImagePolicyChange {
  groups?: Record<string, boolean>
  add_domains?: string[]
  remove_domains?: string[]
  add_senders?: string[]
  remove_senders?: string[]
}

export const updateImagePolicy = (change: ImagePolicyChange) =>
  post<ImagePolicy>('/image-policy', change)

// --- agent tokens (the MCP endpoint at /mcp) ---------------------------------

export type AgentScope = 'read' | 'organize' | 'draft' | 'send' | 'api'

export interface AgentToken {
  id: string
  name: string
  /** The token's first characters, to tell tokens apart; the secret is shown only once. */
  prefix: string
  /** Always includes "read". */
  scopes: AgentScope[]
  created: number
  last_used: number | null
  /** Unix seconds; null: never expires. */
  expires: number | null
}

export interface AgentTokenInput {
  name: string
  /** Reading is implied and not sent. */
  scopes: Exclude<AgentScope, 'read'>[]
  expires_days: 30 | 90 | 365 | null
  /** The login password; asked whenever sign-in is on. */
  password?: string
}

export const listAgentTokens = () => get<{ tokens: AgentToken[] }>('/agent-tokens').then(r => r.tokens)
export const createAgentToken = (input: AgentTokenInput) =>
  post<{ token: string; info: AgentToken }>('/agent-tokens', input)
export const revokeAgentToken = (id: string) =>
  request<{ ok: boolean }>('DELETE', `/agent-tokens/${encodeURIComponent(id)}`)
