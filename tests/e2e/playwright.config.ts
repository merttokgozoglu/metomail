import { defineConfig } from '@playwright/test'
import { BASE_URL, STORAGE_STATE } from './lib/env'

const CI = !!process.env.CI
// Locally the installed Google Chrome (nothing to download); in CI the
// Chromium that `npx playwright install --with-deps chromium` fetched.
// E2E_CHANNEL overrides either way ("" for Playwright's own Chromium).
const channel = process.env.E2E_CHANNEL ?? (CI ? '' : 'chrome')

const desktop = { width: 1440, height: 900 }
const phone = { width: 390, height: 844 }

export default defineConfig({
  testDir: './specs',
  outputDir: './test-results',
  timeout: 45_000,
  expect: { timeout: 10_000 },
  forbidOnly: CI,
  retries: CI ? 1 : 0,
  workers: Number(process.env.E2E_WORKERS) || (CI ? 3 : 4),
  reporter: CI
    ? [['list'], ['github'], ['html', { open: 'never', outputFolder: 'playwright-report' }]]
    : [['list'], ['html', { open: 'never', outputFolder: 'playwright-report' }]],
  use: {
    baseURL: BASE_URL,
    channel: channel || undefined,
    headless: true,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    // Deterministic dates in the list ("Dec 14") and no surprises from the
    // host's locale.
    locale: 'en-US',
    timezoneId: 'UTC',
  },
  projects: [
    // First-run setup and account creation through the UI, then the other
    // accounts through the API and their first sync. Everything else needs it.
    { name: 'setup', testMatch: /setup\.ts$/, use: { viewport: desktop } },
    {
      name: 'desktop',
      testMatch: /(corpus|list|navigation)\.spec\.ts$/,
      dependencies: ['setup'],
      fullyParallel: true,
      use: { viewport: desktop, storageState: STORAGE_STATE },
    },
    {
      name: 'phone',
      testMatch: /(corpus|list|navigation)\.spec\.ts$/,
      dependencies: ['setup'],
      fullyParallel: true,
      use: { viewport: phone, isMobile: true, hasTouch: true, deviceScaleFactor: 3,
             storageState: STORAGE_STATE },
    },
    // Main flows change mail and settings: one worker, in order.
    {
      name: 'flows',
      testMatch: /(flows|auth|agents)\.spec\.ts$/,
      dependencies: ['setup'],
      use: { viewport: desktop, storageState: STORAGE_STATE },
    },
  ],
})
