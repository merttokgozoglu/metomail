# Contributing to metomail

metomail is a small project with a high bar for one thing: never losing or
leaking anyone's mail. Contributions of every size are welcome as long as
they keep that bar.

Issues and pull requests go to the project's home,
<https://github.com/merttokgozoglu/metomail>. On a GitLab copy, issues and
merge requests work the same way; CI runs there from `.gitlab-ci.yml`.

## Ways to help

- **Provider reports.** "It works with X" or "X fails like this" is the most
  useful issue there is: the provider, whether it worked, and the IMAP and
  SMTP host, port and security that did (no passwords). GitHub has a
  *Provider report* template for it.
- **Bugs.** Include what you did, what happened, and the server log around
  it (`docker compose logs metomail`). Remove addresses and subjects you do
  not want public.
- **Code.** Small, focused pull requests are easiest to review. For anything
  bigger than a bug fix, open an issue first so we can agree on the shape.

## Development

[docs/development.md](docs/development.md) covers the dev stack (metomail
next to a real Dovecot server), tests and conventions. Before opening a pull
request, run what CI runs:

```bash
ruff check metomail tests && ruff format --check metomail tests && mypy metomail
METOMAIL_TEST_IMAP=127.0.0.1:11143 pytest
(cd frontend && npm run lint && npm test && npm run build)
```

CI also builds the container image, starts it, and runs the installers
against it.

If a change alters what the UI looks like, regenerate the screenshots in
`docs/images` with `scripts/screenshots` (it needs the dev Dovecot and
headless Chrome; the script's header says how).

## Pull requests

- One topic per pull request, with tests for the behaviour it changes.
- Changes that reach the IMAP server need an end-to-end test in
  `tests/integration` that checks the server, not just the local index.
- Describe user-visible changes in `CHANGELOG.md` under *Unreleased*.
- By contributing you agree that your contribution is licensed under the
  project's license, AGPL-3.0-or-later.

## Code of conduct

Be kind and assume good faith. See [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
