# Contributing to metomail

Thanks for helping. metomail is a small project with a high bar for one
thing: never losing or leaking anyone's mail. Contributions of every size are
welcome as long as they keep that bar.

## Ways to help

- **Provider reports.** "It works with X" or "X fails like this" is the most
  useful issue there is. Use the *Provider report* template.
- **Bugs.** Include what you did, what happened, and the server log around
  it (`docker compose logs metomail`). Remove addresses and subjects you do
  not want public.
- **Code.** Small, focused pull requests are easiest to review. For anything
  bigger than a bug fix, open an issue first so we can agree on the shape.

## Development

See [docs/development.md](docs/development.md) for the dev stack, tests and
conventions. Before opening a pull request:

```bash
ruff check metomail tests && mypy metomail
METOMAIL_TEST_IMAP=127.0.0.1:11143 pytest
(cd frontend && npm run lint && npm test)
```

CI runs the same checks, the end-to-end tests against Dovecot, and builds the
container image.

## Pull requests

- One topic per pull request, with tests for the behaviour it changes.
- Changes that reach the IMAP server need an end-to-end test that checks the
  server.
- Describe user-visible changes in `CHANGELOG.md` under *Unreleased*.
- By contributing you agree that your contribution is licensed under the
  project's license, AGPL-3.0-or-later.

## Code of conduct

Be kind and assume good faith. See [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
