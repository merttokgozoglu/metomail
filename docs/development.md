# Development

## The development stack

`docker-compose.dev.yml` runs metomail against a real Dovecot IMAP server, so
everything — sync, moves, flags — can be tried without touching a real
mailbox.

```bash
docker compose -f docker-compose.dev.yml up -d --build
scripts/demo-seed            # a realistic fictional inbox for demo@metomail.test
scripts/dev-seed             # awkward edge cases for dev@metomail.test
```

Open <http://localhost:19700> (login disabled, loopback only) and add an
account with IMAP server `dovecot`, port `143`, security *None*, user
`demo@metomail.test`, password `devpassword`, and SMTP turned off.

Dovecot here accepts any user name with that password, and each user gets
its own empty mailbox with Sent, Drafts, Trash, Junk, Archive and a folder
with a space in its name.

## Backend

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
ruff check metomail tests
mypy metomail
pytest                                    # unit tests
METOMAIL_TEST_IMAP=127.0.0.1:11143 pytest # plus end-to-end tests against the dev Dovecot
```

The end-to-end tests (`tests/integration`) need `notmuch` and `mbsync` on the
machine running pytest and skip themselves otherwise. On macOS, run them in a
container:

```bash
docker build -t metomail-test -f dev/test.Dockerfile .
docker run --rm --network metomail-dev_default -e METOMAIL_TEST_IMAP=dovecot:143 \
    -v "$PWD":/src metomail-test
```

Run the server from a checkout with `metomail serve` (set
`METOMAIL_DATA_DIR` to a scratch directory).

## Web UI

```bash
cd frontend
npm ci
npm run dev      # Vite on :5173, proxies /api to :9700
npm run lint     # TypeScript + ESLint
npm test         # Vitest
npm run build
```

## Conventions

- Every subprocess call is list-argv with `--` before user-influenced
  arguments; tag changes go through `notmuch tag --batch` on stdin.
- Anything a sender controls (headers, MIME types, file names, HTML) is
  treated as hostile. Add a test with the hostile shape when you touch it.
- A change that reaches the IMAP server needs an end-to-end test that checks
  the server, not just the local index.
- Comments explain why; the code says what.

## Pitfalls

- `mbsync` refuses to send a password over plain IMAP unless `AuthMechs` is
  set; the generated config does this only for `security: none`.
- Xapian allows one writer: a `notmuch tag` during `notmuch new` fails at
  once. `metomail/notmuch.py` retries writers briefly.
- notmuch's `folder:` matches if *any* file of a message is in the folder,
  which is what tag reconciliation relies on for Gmail's duplicate copies.
- The upstream `dovecot/dovecot:2.3` image is amd64-only; the dev image is
  built from Debian so it runs natively on arm64 as well.
