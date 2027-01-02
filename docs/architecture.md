# Architecture

metomail is one Python process (FastAPI under uvicorn) that also serves the
React UI, plus two external programs it drives: `mbsync` for IMAP
synchronisation and `notmuch` for indexing and search.

## Data flow

1. **Sync.** For each account a worker thread wakes every
   `METOMAIL_SYNC_INTERVAL` seconds, or immediately after you do something.
   It regenerates the account's `mbsyncrc` and `notmuch-config`, applies
   queued local changes, runs `mbsync` (pipelining adapts to the server's rate
   limits), indexes new mail with `notmuch new`, and reconciles tags.
   `progress.py` measures the bytes mbsync has read against the account's
   last sync, for the percentage and the time left.
   mbsync asks for the UID and flags of every message in a folder each time,
   which takes minutes for a large one. `lists.py` keeps that list, and
   before mbsync runs, asks the server for the flags that have changed
   (CONDSTORE). mbsync then connects through `relay.py` (its `Tunnel`), which
   passes everything on and answers only that question: it asks the server in
   the same session for the UIDs of all messages there are, and gives mbsync
   a line for each. mbsync's own rules for flags and deletions stay as they
   are. It deletes the local copy of a message that is not in the list, so
   which messages there are is never concluded from an older list. When their
   number is not the folder's, or one goes meanwhile, mbsync's question goes
   to the server as it is; so it does once a day, to compare. Should the relay
   fail, the same sync runs again without it. All this is for folders whose
   list takes five seconds or more.
   A crash or a power loss can leave NUL bytes or half a line at the end of a
   folder's `.mbsyncstate.journal`, which mbsync then refuses for good.
   `mbsync_journal.py` cuts that end off before mbsync runs, so that mbsync
   recovers, unless the folder could then get a message twice. A folder that
   mbsync refuses all the same is named on the page, with the time it last
   synced.
   A folder that was deleted and made again on the server has a new
   UIDVALIDITY. mbsync accepts that when no message it has paired contradicts
   it, but goes on from the old folder's last number, and would never fetch the
   messages up to that one. `mbsync_state.py` sees the new UIDVALIDITY in
   mbsync's state file, sets that number (`MaxPulledUid`) to 0, drops the pairs
   whose message is not here, and mbsync runs once more. When mbsync refuses the folder, and no message is in it here, its
   state file goes and mbsync begins anew. With messages here nothing is
   changed: they may be the only ones there are. The page then says what
   happened ([how to go on](deployment.md#a-folder-that-was-made-again-on-the-server)).
2. **Read.** API requests run `notmuch search` / `notmuch show` against the
   account's own database. Gmail syntax is translated by
   `metomail/query.py`, a tokenizer rather than a pile of regexes, so
   operators are only recognised where they stand as operators.
   Words are also looked for in attached documents, see
   [below](#searching-inside-attached-documents).
3. **Write.** An action (archive, trash, spam, move, star…) changes tags at
   once, so the UI is right immediately. Read/starred/replied state travels
   as Maildir flags that mbsync pushes. Moves, deletions and the Sent copy of
   mail you send are queued and applied **on the server first** by the sync
   worker (`UID MOVE`, `UID EXPUNGE`, `APPEND` — `metomail/imap.py:
   WriteClient`), before mbsync runs; mbsync then mirrors the result. A move
   is one server operation, so a server that refuses a copy (quota, size
   limits) can never be left without the original. Servers without `MOVE`
   get a copy, a `\Deleted` flag and an expunge; without `UIDPLUS` that
   expunge would take every flagged message in the folder, so other
   messages' flags are lifted for it and put back. A retry copies again
   rather than guess which copy is the message. Network and login
   failures keep changes queued without using up retries. mbsync runs with
   `Expunge Near`: it never expunges on the server, where another client
   may have flagged a message `\Deleted` and still expects to undelete it.

## Folders are the source of truth

Tags such as `inbox`, `sent`, `draft`, `spam`, `deleted` and `archive` are
derived from which folders a message's files are in, and reconciled after
every sync. This is what makes changes made on other devices show up here,
and what makes local changes stick: archiving *is* a move out of INBOX, made
on the server and mirrored by the next sync. The one exception is Gmail's
Inbox, which is a label (see below).

Read, starred and replied state travel as Maildir flags, which notmuch keeps
in step with the `unread`, `flagged` and `replied` tags.

## Which copies an action moves

Several files can share a Message-ID: mail you send to yourself sits in both
INBOX and Sent, and a sender can reuse the Message-ID of a message you
already have. notmuch shows them as one message. Every action therefore
carries the view it was taken in and moves only the copies in that folder:
archiving from the inbox moves the INBOX copy, trashing a conversation in a
user folder moves the copies in that folder. Without a view (a search, a
label), copies in Sent and Drafts are never moved, and "move to Inbox" only
restores from Archive, Trash and Spam. On the server, a message is found by
Message-ID inside that one folder; when several messages there share the
Message-ID, the action is refused rather than applied to all of them. With
no view (a search), the inbox copy is taken, or the only copy outside Sent
and Drafts; when several remain, the message is left alone and the UI says
so.

## Two topologies

Probing the server once, when an account is added, decides between:

- **folders** — every server except Gmail. A message lives in one folder;
  archive/trash/spam are moves.
- **allmail** — Gmail. Every message is in *All Mail*; other folders are
  labels. metomail syncs All Mail, Sent, Drafts, Spam and Trash. The Inbox
  is a label too, so `inbox` follows Gmail's `\Inbox` label (incrementally,
  and compared in full once a day) instead of a second copy of every inbox
  message. The exception is an account's first download: All Mail arrives
  oldest first, so INBOX is mirrored as well until All Mail holds every
  message in it, and the mirror is then retired (its channel and sync state
  go before its files, so mbsync never sends the removal to Gmail).
  Archiving removes the Inbox label; moving to Trash or Spam
  copies out of All Mail, restoring moves out of Trash or Spam, and label
  changes are `X-GM-LABELS` stores — Gmail's documented semantics, through
  the same `WriteClient`. Labels are imported with `X-GM-LABELS`,
  incrementally via CONDSTORE; Gmail labels named like a system tag (e.g.
  "Spam") become "Spam (label)".
  They are matched on Message-ID. Where that does not lead to the message (Gmail
  stops reading at a broken header line, and notmuch has its own ids,
  `notmuch-sha1-…`, for missing ones and those over 189 bytes), its UID does,
  through mbsync's state and the file's name. Each sync reads the labels of new
  mail first. Then it asks for the UIDs of what changed, puts them on a list, and
  reads the labels of what is on it. Where Gmail refuses a batch or ends the
  connection, metomail asks for it in halves, over a new connection if need be,
  until the message that it is about is alone. That one, and what mbsync has not
  stored yet, stays on the list for up to 300 syncs; the others do not wait.

## Local archives and imports

A **local archive** is an account with no server (`kind: "local"`), for Tuta,
which offers no IMAP, and for Maildir backups of servers that are gone. Its
Maildir is the source of truth: the same queue of moves and deletions is
applied to its files by `localstore.LocalClient`, which offers
`WriteClient`'s interface: found by Message-ID in one folder, all of the
files there that share it, and a move is one `rename` per file. Its sync is:
index, apply the queue, index, reconcile. Files that share a Message-ID are
moved together. Only those that hold the same mail as the one shown are
deleted with it.

`sources.py` reads a Tuta export or a Maildir backup as (folder, file,
flags), maps folder names to roles and names what it cannot read.
`importer.py` decides by content what the account already has, and either
delivers the files into a
local archive (written to `tmp/`, linked into `cur/`) or queues an `APPEND`
of each to an IMAP account's server, like a Sent copy. Those wait in a lane
of their own: a sync applies your changes, runs mbsync and indexes, and only
then, when nothing was left to pull, uploads for two minutes. What the server
has is known then, and a message that came from it since the import is not
uploaded again. The next sync follows at once and brings the uploads down.
A digest of every imported message is kept in the `imported_messages` table so
an import never repeats itself ([import.md](import.md)).

An archive's folders have the names their owner gave them. Only an IMAP
account's are spelled the way mbsync does it (`mbsync.local_folder`). 1.5.0
spelled an archive's so, too; `localstore.Spelling` takes a name for such a
spelling only when the folder it stands for is there or was imported. An
import and the sync of an archive take turns with its files (`files.lock`, and
`files.next` for whose turn it is): notmuch drops the labels of mail that is
moved while it indexes.

## Searching inside attached documents

notmuch indexes the text of a message and the names of its attachments, and
offers no way to add text to a message from outside. So the text of attached
documents is in an index of its own, `accounts/<id>/attachments.db` (SQLite
FTS5), which `attachments.py` keeps. It can always be made again from the mail.

- **Reading.** After each sync, a thread that all accounts share asks notmuch
  (`lastmod:`) which messages are new or changed, and has `extract.py` read those
  whose attachments look like documents, the newest first. That is a program of
  its own, and it reads every message in a process of its own that has given up
  everything else before ([security boundaries](#security-boundaries)). It stops
  while less than 1 GB is free on the disk.
- **Searching.** `query.py` asks the index for the messages that have a word, and
  puts them beside it: `invoice from:ana` becomes
  `(invoice OR id:"…" OR id:"…") from:ana`. Everything else is still notmuch's:
  dates, labels, `-`, `OR`, order, counts, and which messages an action on a whole
  search takes. A search that gets too long for the argument of a program, as it
  does with a word that is in thousands of documents, goes as a named query into a
  copy of notmuch's config file, in memory. One that would name more than 100,000
  messages is not looked for in documents, and the answer says so.
- **What was read** is noted for each message with the sizes of its files. A
  message that changes is read again only if these do: moving or marking it
  costs nothing, and a draft's file gives way to the one that was sent. Reading
  that ended for want of memory or time is tried again after ten minutes, three
  times in all, and what was known before stays meanwhile. What
  has left the mailbox is removed only after a complete `notmuch new`.
- **Languages.** One index has the words as they are, for phrases, `word*` and
  `+word`, without accents and with ı as i; another one has their English stems,
  as notmuch does.

## Accounts and isolation

Each account has its own Maildir and its own notmuch database. A malformed or
hostile message in one account cannot affect another's index, and an account
can be removed by deleting two directories.

## Storage

`metomail.db` (SQLite, WAL) holds the login password hash, sessions (as
hashes of their tokens), agent tokens (as SHA-256 hashes), account records,
label display settings, preferences and the queue of pending changes. Mail credentials — passwords,
or a Google sign-in's refresh and access tokens — are kept in per-account
files with mode 0600, never in the database or in API responses.

## Signing in to mail servers

An account signs in with a password or, for Google, with OAuth 2.0
([oauth.md](oauth.md)). Everything that talks to the server asks
`Accounts.credential()` for a `Password` or a `Bearer` token; a token is
refreshed shortly before it expires, under a file lock shared by every process
that may need one. IMAP and SMTP send a token with SASL XOAUTH2; mbsync gets
it from its `PassCmd` (`metomail oauth-token`) and needs Cyrus SASL's XOAUTH2
plugin. The sync worker refreshes the token before each mbsync run, so a
revoked or expired grant is reported as a sign-in problem rather than as
whatever mbsync makes of it.

## Security boundaries

See [SECURITY.md](../SECURITY.md) for the threat model. In short: a single
password with scrypt hashing; sessions bound to the password (changing it
signs everyone out and revokes agent tokens); CSRF tokens on every write plus an Origin check;
message HTML rendered in a sandboxed frame without scripts and with a
Content-Security-Policy that blocks remote content until allowed; MIME types
declared by senders never echoed back; every subprocess call list-argv with
`--` before queries and tag changes passed on stdin. What parses attached documents
(PDFium, zip, XML) runs in a process per message without rights: a seccomp filter
that knows a short list of system calls, so no files, network, other processes or
signals, and limits on memory and time. Where that cannot be had, which is checked
at every start, no document is read. Its answer is taken as data from a stranger.
Agents use their own
tokens (stored hashed), which reach a fixed list of endpoints by scope and
never the session, settings or "delete forever".

## Code map

| Module | Role |
|---|---|
| `app.py` | FastAPI app, middleware (auth, CSRF, agent tokens, headers), static UI |
| `agents.py`, `mcp.py` | agent tokens and what they reach; the MCP endpoint and its tools ([agents.md](agents.md)) |
| `api/` | HTTP routes |
| `context.py` | shared objects of a running server |
| `attachments.py`, `extract.py` | searching inside attached documents: the index and its upkeep; the program that reads them |
| `accounts.py` | account records, paths, secrets |
| `credentials.py`, `oauth.py` | passwords and tokens; Google sign-in, token refresh |
| `imap.py` | connecting, probing folder roles, server-side moves and deletes |
| `providers.py` | presets for well-known providers |
| `mbsync.py` | generated mbsync config, running mbsync |
| `mbsync_journal.py` | mending mbsync's journal after a crash |
| `mbsync_state.py` | mbsync's state of a folder that was made again on the server |
| `lists.py` | what a large folder has on the server, kept between syncs |
| `relay.py` | between mbsync and the server: answers with those lists |
| `maildir.py` | notmuch config, folder-derived tags |
| `sync.py` | per-account workers |
| `progress.py` | how far a sync is and how long it will still take |
| `localstore.py` | a local archive's Maildir: delivery, and the queue applied to its files |
| `sources.py` | finding the folders and files of Tuta exports and Maildir backups |
| `importer.py` | importing them: what is new, and where it goes |
| `outbox.py` | messages on their way to a server, and those it refused, as files |
| `actions.py` | archive, trash, spam, move, flags, labels |
| `service.py` | reading: thread lists, threads, sidebar, attachments |
| `notmuch.py` | safe wrapper around the notmuch CLI |
| `query.py` | Gmail search syntax → notmuch |
| `mime.py` | message parts, inline images, calendar invitations |
| `gmail.py` | Gmail label import |
| `smtp.py` | building and sending mail |
| `auth.py`, `store.py`, `prefs.py`, `translate.py` | the rest |

The web UI (`frontend/src`) starts at `main.tsx` → `AuthGate.tsx` (sign-in)
→ `App.tsx` (accounts, Settings, the first-account form) →
`mailbox/Mailbox.tsx`, one account's mailbox, which puts together:

| Module (`frontend/src/mailbox/`) | Role |
|---|---|
| `useThreadList.ts` | the page on screen: rows, snippets, cursor, checked rows |
| `useOpenThread.ts` | the open conversation, next and previous, the list's scroll position |
| `useViewHistory.ts` | sidebar views and searches, the phone's drawer, Back |
| `useListActions.ts` | archive, trash, spam, read, star, move, labels, and their Undo |
| `useCompose.ts` | the message being written: new, reply, forward, a saved draft continued |
| `useShortcuts.ts` | keyboard shortcuts |
| `useSyncRefresh.ts` | refreshing the list while a sync runs |
| `MailboxHeader.tsx`, `ListToolbar.tsx`, `Toast.tsx`, `LabelMenu.tsx`, `ShortcutHelp.tsx`, `EmptyState.tsx` | parts of the screen |

`Sidebar`, `ThreadList`, `ThreadView`, `ComposeDialog`, `Settings` and the
other components sit in `frontend/src` itself; `api.ts` is the typed HTTP
client.
