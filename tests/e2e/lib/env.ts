/** Where the stack under test is. `./run` sets these; the defaults match it. */
import path from 'node:path'

const env = process.env

export const E2E_DIR = path.resolve(__dirname, '..')
export const STATE_DIR = path.join(E2E_DIR, '.state')
/** The signed-in browser state every test but the first-run one starts from,
 *  with the flows account current. */
export const STORAGE_STATE = path.join(STATE_DIR, 'storage.json')
/** The same, with another account current (the app keeps it in localStorage;
 *  an init script would also run in the sandboxed message frames). */
export const storageFor = (account: string) => path.join(STATE_DIR, `storage-${account}.json`)
/** Account ids and seeded counts, written by the setup project. */
export const ACCOUNTS_FILE = path.join(STATE_DIR, 'accounts.json')

export const BASE_URL = env.E2E_BASE_URL || 'http://127.0.0.1:9815'
/** The metomail container: `docker exec` there prints the setup code. */
export const APP_CONTAINER = env.E2E_CONTAINER || 'mm-e'
/** The SMTP sink (Mailpit) container; its API is read through `docker exec`. */
export const MAILPIT_CONTAINER = env.E2E_MAILPIT || 'mm-e-mailpit'

/** IMAP as the test runner reaches it (seeding). */
export const SEED_IMAP_HOST = env.E2E_SEED_IMAP_HOST || '127.0.0.1'
export const SEED_IMAP_PORT = Number(env.E2E_SEED_IMAP_PORT || 11143)
/** IMAP and SMTP as metomail reaches them, inside the Docker network. */
export const IMAP_HOST = env.E2E_IMAP_HOST || 'dovecot'
export const IMAP_PORT = Number(env.E2E_IMAP_PORT || 143)
export const SMTP_HOST = env.E2E_SMTP_HOST || MAILPIT_CONTAINER
export const SMTP_PORT = Number(env.E2E_SMTP_PORT || 1025)

/** The test Dovecot accepts any user with this password. */
export const MAIL_PASSWORD = 'devpassword'
/** The web UI password the first-run test chooses (a throwaway test value). */
export const UI_PASSWORD = env.E2E_UI_PASSWORD || 'e2e-ui-password'

export const USER_PREFIX = env.E2E_USER_PREFIX || 'e-'
export const DOMAIN = 'metomail.test'
export const user = (name: string) => `${USER_PREFIX}${name}@${DOMAIN}`
