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
with a space in its name. It also offers XOAUTH2 and accepts `devpassword`
as the bearer token, which is how `tests/integration/test_oauth.py` runs the
Google sign-in path end to end against a fake token endpoint
(`tests/fake_google.py`).

## Backend

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
ruff check metomail tests
mypy metomail
pytest                                    # unit tests
METOMAIL_TEST_IMAP=127.0.0.1:11143 pytest # plus end-to-end tests against the dev Dovecot
```

The end-to-end tests (`tests/integration`) need `notmuch` and `mbsync` (with
Cyrus SASL's XOAUTH2 plugin, `libsasl2-modules-kdexoauth2` on Debian and
Ubuntu) on the machine running pytest and skip themselves otherwise. On macOS, run
them in a container; on Ubuntu 26.04 as well, whose AppArmor keeps `/usr/bin/mbsync`
from the tests' files:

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

## README figures and the website

The README's figures are SVG files drawn by a script from numbers written in
it, each with a light and a dark version:

```bash
scripts/readme-graphics      # docs/images/readme/*-{light,dark}.svg
scripts/screenshots          # docs/images/*.png from the demo mailbox (see the script)
```

Change a number in `scripts/readme-graphics` only with a new measurement and
say where it comes from. The metomail.com site in `site/` reuses the same
images:

```bash
scripts/build-site           # _site/: index.html, styles, images, CNAME
python3 -m http.server --directory _site 8787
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

- The generated mbsync config always names the mechanism: `LOGIN` for
  passwords, `XOAUTH2` for Google sign-in. Left unnamed, isync picks the
  best one the server offers that Cyrus SASL supports, which with the XOAUTH2
  plugin installed is XOAUTH2 on Gmail: the password goes out as a token and
  is refused. (Over plain IMAP, mbsync also refuses to send a password
  without it.)
- With `AuthMechs XOAUTH2`, isync 1.5 reports a refused token as "IMAP wants
  more steps despite successful SASL authentication" and then aborts (exit
  134); a missing SASL plugin shows as "selected SASL mechanism(s) not
  available". `mbsync.parse_line` maps both.
- Xapian allows one writer. With notmuch 0.39 a `notmuch tag` during
  `notmuch new` waits for the lock (older versions failed at once, which
  `metomail/notmuch.py` still retries), so a long index run delays UI actions.
- `notmuch new` exits 75 when a file vanishes while it scans (mbsync renamed
  it); the rest is indexed. During a first download metomail indexes while
  mbsync runs and accepts that; otherwise it indexes only between runs,
  since a rename from `new/` to `cur/` mid-scan can drop a message.
- notmuch's `folder:` matches if *any* file of a message is in the folder,
  which is what tag reconciliation relies on for Gmail's duplicate copies.
- The upstream `dovecot/dovecot:2.3` image is amd64-only; the dev image is
  built from Debian so it runs natively on arm64 as well.
- Building the image needs BuildKit (`docker buildx`): the web UI stage runs
  on the build machine's own platform (`--platform=$BUILDPLATFORM`). The
  legacy builder fails with `failed to parse platform : ""`; Ubuntu's
  `docker.io` package ships without buildx (`apt install docker-buildx`), or
  build elsewhere and move the image with `docker save | docker load`.
