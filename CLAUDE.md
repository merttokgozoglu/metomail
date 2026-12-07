# metomail — notes for coding agents and contributors

Self-hosted, local-first webmail: mbsync mirrors IMAP to Maildir, notmuch
indexes it, a FastAPI server (`metomail/`) serves a React UI (`frontend/`).
Read `docs/architecture.md` first, then `docs/development.md`.

## Ground rules

- Never lose mail. Anything that moves, deletes or rewrites message files or
  touches the IMAP server needs an end-to-end test in `tests/integration`
  that checks the server's state, not just the local index.
- Treat everything a sender controls as hostile: headers, MIME types, file
  names, Message-IDs, folder names, HTML. Validate or escape it before it
  reaches a notmuch query, argv, a response header or markup.
- Subprocess calls are list-argv with `--` before queries; tag changes go
  through `Notmuch.tag_batch` (stdin, percent-encoded tags).
- Mail credentials live only in `accounts/<id>/*-password` or, for Google
  sign-in, `accounts/<id>/oauth*.json` (0600). Never put them in the
  database, logs or API responses; credentials and tokens keep out of `repr`.
- Folders are the source of truth for `inbox`/`sent`/`draft`/`spam`/
  `deleted`/`archive`; tags follow folders (`maildir.reconcile`). Gmail's
  Inbox is the exception: `inbox` follows the `\Inbox` label (`gmail.py`).
- Moves and deletions are server-first (`imap.WriteClient` via the queue in
  `actions.py`). Never move or delete message files locally and leave it to
  mbsync: a refused upload would then cost the original.

## Checks

```bash
ruff check metomail tests && mypy metomail
METOMAIL_TEST_IMAP=127.0.0.1:11143 pytest   # after: docker compose -f docker-compose.dev.yml up -d
cd frontend && npm run lint && npm test && npm run build
```
