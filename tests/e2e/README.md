# Browser end-to-end tests

Playwright drives the real web UI in a real browser against a fresh metomail
container, so it sees what pytest and Vitest/jsdom cannot: layout. A message
frame that grows forever, a wide newsletter that pushes the app sideways, a
console error, a message cut off at the bottom.

## Run

```bash
tests/e2e/run --build          # build the image from this checkout, then test
tests/e2e/run                  # reuse $E2E_IMAGE (default metomail:e2e)
E2E_IMAGE=metomail:local tests/e2e/run
```

It needs Docker, Node and `python3`, and locally uses the installed Google
Chrome (nothing to download). The script:

1. reuses the dev stack's Dovecot if one answers on 127.0.0.1:11143
   (`docker compose -f docker-compose.dev.yml up -d dovecot`), or starts its
   own from `dev/dovecot`;
2. starts Mailpit (`mm-e-mailpit`) as the SMTP server, and an empty
   metomail (`mm-e`) with authentication on, on 127.0.0.1:9815;
3. runs `npx playwright test`, then removes what it started.

Anything after `--` goes to Playwright: `tests/e2e/run -- --project=desktop -g c05`.
`--keep` leaves the containers up; `npx playwright test --project=desktop --no-deps`
then reruns tests against them without the first-run setup.
The HTML report is in `tests/e2e/playwright-report` (`npm run report`).
Settings: `E2E_PREFIX`, `E2E_PORT`, `E2E_IMAGE`, `E2E_NETWORK`, `E2E_CHANNEL`,
`E2E_WORKERS` (see `run` and `lib/env.ts`).

## What runs

| Project | Specs | |
|---|---|---|
| `setup` | `first-run.setup.ts` | seeds three mailboxes over IMAP, first-run setup with the setup code, the first account through the form, two more through the API, waits for the first sync |
| `desktop` (1440×900), `phone` (390×844, touch) | `corpus.spec.ts`, `list.spec.ts`, `navigation.spec.ts` | every corpus message opened and checked; the 200-message list; the keyboard shortcuts, Back and Forward between views, a reload, the label picker, and (phone) the drawer |
| `flows` (1440×900) | `flows.spec.ts`, `auth.spec.ts` | inbox, open, archive + undo, trash, star, read/unread, search, compose + send (checked in Mailpit and Sent), a setting that persists, sign-in and sign-out |

After opening each message (`lib/layout.ts`):

- the document, pane and frame heights stop changing within 2 s;
- nothing in the app shell is wider than the window, and the document
  itself does not scroll;
- each frame is as tall as its document (no inner scrollbar, nothing cut
  off), and the message's end marker can be scrolled into view; only content
  wider than any screen (`wide` in `lib/corpus.ts`) may scroll sideways
  inside its frame;
- inline `cid:` images load, and nothing is logged to the console;
- in dark mode (`colorScheme: 'dark'`), message text keeps a 3:1 contrast.

Every test fails on a console error or an uncaught exception, except the
frame's own refusals (remote images, scripts) and errors a test provokes on
purpose (`allowedConsole`).

## The corpus

`fixtures/corpus/*.eml` are real-world shapes, each with its id in the
subject (`[c05]`) and an end marker (`id="e2e-end"` in HTML, `E2E-END` in
text): `100vh` and `height:100%` bodies, a `min-height:100vh` hero, fixed
headers, table newsletters, a 3000×2000 inline image, a 2400px table, long
unbroken lines, dark-mode CSS, `cid:` images, an attached message, plain
text, a quoted reply chain, non-Latin scripts, ISO-2022-JP, Outlook HTML.
`fixtures/seed.py` empties and refills the `e-corpus@`, `e-flows@` and
`e-bulk@metomail.test` mailboxes (200 messages for the list).

To add a message: drop an `.eml` with a new `[cNN]` subject and an end
marker into `fixtures/corpus/`, and describe it in `lib/corpus.ts`.

## Known bugs

`lib/known-bugs.ts` lists product bugs the suite found that are not fixed
yet; their tests are marked `test.fail()` so CI stays green. When a fix lands
the test starts to pass, Playwright reports it as "expected to fail", and
the line comes out.
