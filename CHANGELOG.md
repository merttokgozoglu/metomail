# Changelog

All notable changes to metomail are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [1.8.0] - 2027-01-02

### Added

- **Search finds words inside attached PDF, Word, Excel, PowerPoint and OpenDocument
  files**, and the row names the file. All operators work with it. After the update
  metomail reads the documents you already have, the newest first and with the
  lowest priority; until it is through, the results say so. Settings → Accounts
  shows how many can be searched, and how many cannot: scanned pages, for one, are
  pictures, and there is no OCR. Agents get the file's name, not its text. The
  documents are read on your server by a process that can do nothing else. Linux on
  x86-64 and arm64 only, which the image is for; `METOMAIL_ATTACHMENT_SEARCH=false`
  turns it off. More in the [search guide](docs/search.md#inside-attached-documents).

### Fixed

- **A search that begins with something to leave out finds only what it should.**
  `is:read older_than:2y` and `-from:ana invoice` found nearly all mail: all but
  the messages that are both unread and old, or both from Ana and about an
  invoice. With the minus or `is:read` last, the search was right. In all versions
  so far. A script of yours that selects mail by such a search through the HTTP API
  acted on all that was found.
- **"near" and "adj" in a search are words**, also in "near-term". notmuch has
  operators of that name, and a search with such a word could find nothing at all.
  In capitals they still are operators: `invoice NEAR/5 overdue`.
- **`in:inbox is:unread` finds what is unread in the inbox.** It listed the whole
  inbox and all unread mail: of two `is:`, `in:`, `label:`, `from:` or `subject:`,
  one was enough, and `after:` with `before:` found all mail. In all versions so far.
- **`from:(alice OR bob)` looks for senders.** The "from:" was dropped, and any mail
  with one of the words found; after a minus, so was the minus. The same for `to:`,
  `subject:`, `label:` and the others.
- **Signs in a search do not matter**, as in a pasted "Europe -> Asia", which found
  other mail than it should.
- **A page of the list stays turned.** When a sync ended while the next page was
  being loaded, the page before came back. In the same way the list before could
  replace what was searched for.
- **What e or # is for does not change under your hands**: when new mail moves the
  rows, the marked one stays the same conversation.
- **A conversation opens at its top**, and no longer as far down as the list, or the
  one before it, was scrolled.
- **A slow answer changes nothing behind your back.** While a sync was writing, a
  label or an archive could take seconds. Who had gone on meanwhile could have the
  conversation before on screen again while e and # were for the next one, or saw one
  open that they had not asked for.
- **Pasted text is found**: "order ready...", `docker run --rm` and „near miss“ were
  errors, or took the rest of the search for text.
- A script that acts on a whole search through the HTTP API gets what the list shows:
  nothing from Spam and Trash unless the search asks for it, and an error for a search
  by size, which was left out of account.
- When notmuch gives no answer, because memory is short for one, the page says so,
  and not that nothing was found.

## [1.7.2] - 2027-01-02

### Fixed

- **Mail is synced in rootless Podman on Ubuntu 26.04.** No message ever came
  there. Ubuntu has an AppArmor profile for `/usr/bin/mbsync` that allows it
  little more than `~/Mail`, and it also applied to the mbsync in metomail's
  container, which could not read its config file. In the image mbsync is now at
  another path. Update the image, and the mail comes; nothing has to be changed
  on the computer. (Rootless Docker should have had the same fault, and the same
  cure; not tried.) Without a container, mbsync needs a permission: the
  [deployment guide](docs/deployment.md#mbsync-may-not-read-its-config-file) has
  it.
- **When mbsync cannot open its config file, the page says so**, and what to do,
  instead of "Some messages could not be synced; will retry".

Coming from 1.7.0, you also get what is new in [1.7.1](CHANGELOG.md), which was not
released as an image: Gmail messages with a long Message-ID reach the inbox and get
their labels (the first sync after the update puts right what was missed), labels are
not missed when Gmail gives no answer, previews begin with the message's first words,
and a "|" stays in a sender's name. On other servers, a folder that is made again no
longer lacks its first messages here. One that lost messages this way before is not
found by it: the [deployment guide](docs/deployment.md#a-folder-that-was-made-again-on-the-server)
says how to get them.

## [1.7.1] - 2027-01-01

### Fixed

- **A folder that was emptied, deleted and made again on the server no longer
  lacks its first messages here.** mbsync went on from the old folder's last
  number, and never fetched the new messages up to that one; nothing said so.
  The same happened to new messages in a folder that was restored with its old
  ones. They were safe on the server all the time. metomail now sees that the
  folder is a new one and has mbsync go through all of it. A folder that lost
  messages this way before this update is not found by it: to get them, put the
  folder aside as the [deployment guide](docs/deployment.md#a-folder-that-was-made-again-on-the-server)
  has it. Gmail accounts were not affected. (One case is left, with isync 1.5:
  a folder that is restored between two syncs, right after a message was deleted
  from it here. A new message that gets that one's number is then marked as
  deleted on the server.)
- **A folder made again on the server while it was empty here syncs again.**
  With isync 1.5, mbsync could refuse it for good though there was nothing to
  lose.
- **When messages from before are still here, the page says what happened** and
  that they stay as they are, instead of "will retry". metomail removes and
  uploads none of them, for they may be the only ones left. The deployment guide
  says how to go on, also for a folder in another one, and the log names all
  folders that this is about.
- **Gmail: mail with a long Message-ID reaches the inbox, and gets its labels.**
  notmuch keeps an id of up to 189 bytes and stores a longer one under another
  name, where metomail did not look: such a message was in All Mail and in the
  search, but not in the inbox. The same goes for messages that Gmail gives no
  Message-ID for, as their header has a broken line, and for those that have
  none. The first sync after the update puts right what was missed, in both
  directions: what was archived in Gmail leaves the inbox here as well. (Only
  your own labels on a message with a broken header wait for their next change.)
- **Gmail: labels are not missed when Gmail gives no answer.** metomail went on
  behind the messages it had none for: when the connection ended half way, and
  when Gmail refused a whole batch for one message in it. It now looks for that
  message at once, over a new connection if need be, reads the others without it,
  and asks again for what is missing with the next syncs. New mail is read first,
  so that trouble with older messages does not keep it out of the inbox; if you
  change something while a sync runs, it comes with the next one.
- **Gmail: when All Mail is made anew on the server, the inbox here stays as it
  is** until mbsync has gone through it, and labels that are gone at Gmail go here
  too.
- **One message with an odd Message-ID no longer stops the others.** A line break
  hidden in it ended Gmail's label pass at every sync, kept the previews of the
  whole page away, and made an agent's search or reading of a conversation fail.
  Actions now leave such a message alone and say so. An id in a charset that
  nobody knows is read as notmuch reads it, so that such mail reaches the inbox.
- **The preview in the list shows the message's first words.** It began with
  what no mail program shows, like the "96" and "<!--" of Outlook's settings or
  the page's title, and with long links and rows of asterisks where a newsletter
  has those in its plain-text form. It now comes from the form that the reader
  shows, without what a reply quotes. An agent's search results have the same
  preview.
- **One message can no longer keep the previews of a whole page away.** A number
  of some thousand digits where HTML names a character (`&#65;`) did, and an
  agent's search failed with it.
- **A reply quotes the text of a message without a plain-text form as a browser
  shows it**, and so does what an agent reads: without the page's title and
  Outlook's settings, and with table cells apart.
- **A sender's name keeps its "|".** "Shop | News" was listed as "Shop , News".
- A search by size lists messages with a long, folded or missing Message-ID too.

## [1.7.0] - 2027-01-01

### Changed

- **A sync of a large mailbox takes seconds instead of minutes.** mbsync asks
  for the flags of every message in a folder with every sync, and Gmail needs
  two minutes to list 445,000 of them. metomail now keeps that list, asks the
  server only which flags have changed and which messages there are, and hands
  mbsync the result. Once a day the server still gives the whole list, and the
  log says how it differs from the one that was kept. This is for folders whose
  list takes five seconds or more, on servers that number their changes
  (CONDSTORE: Gmail, iCloud, Fastmail, Dovecot and others). The first sync
  after this update still takes its time.

### Fixed

- **A folder no longer stops syncing for good after a power loss.** A crash can
  leave NUL bytes or half a line at the end of mbsync's journal for a folder,
  and mbsync then refused that folder with every sync. metomail now cuts that
  end off, says so in its log, and mbsync goes on from there. With isync 1.4
  (Ubuntu 24.04) it leaves the journal alone when a message could then arrive
  or be uploaded twice; the Docker image has isync 1.5, which keeps what it
  needs to prevent that.
- **The page names a folder that does not sync, and since when**, above the
  list, at the account and in Settings. It said "Some messages could not be
  synced; will retry", also of a folder that had stood still for months.
- **A server that is full is no longer reported as a wrong password** when you
  add or change an account. If it turns the sign-in away for too many
  connections, or only for now, the form says so.
- **The server stops at once while a page is open.** It waited for the page,
  until Docker killed it after ten seconds, and a running mbsync with it. Now
  it ends mbsync itself and is gone in about a second. A message that is being
  sent has up to eight seconds to get through.

## [1.6.0] - 2027-01-01

### Added

- **The sync says where it stands.** Instead of "Syncing" and a bar that only
  moved: which step of how many, which folder, the percentage and the time
  left. They are measured against the account's last sync, so the first sync
  after this update has no estimate. A first download counts the messages that
  have arrived and says how long the folder will still take. The Sync button
  shows the percentage too.

### Changed

- **New mail arrives in half the time in large mailboxes.** A sync that found
  new mail read the list of every folder a second time to see if there was
  more; for a Gmail account with 451,000 messages that was two to three
  minutes. Now only a first download does so, and a sync with a failure or
  with imported messages still to upload.
- The Sync button cannot be pressed while a sync runs: that started the same
  work once more when it was done.

## [1.5.1] - 2026-12-31

Fixes for local archives and imports. If you use either, please update.

### Fixed

- **Local archives: "Delete forever" could delete other mail than the list
  showed.** Some scanners and devices give all they send one Message-ID. Of
  such mail in one folder, all of it was deleted at once. Now only the one you
  see goes, and the next one takes its place; when metomail cannot tell which
  one you saw, it deletes none and says so.
- **Local archives: folders whose names are not plain ASCII, or have an `&`.**
  Mail could not be archived, moved or deleted out of them, though the web UI
  said it was, and mail moved into one went to a second folder with a name like
  "M&APw-nih". Now it works, and the next sync puts mail from such a second
  folder where it belongs. A folder that was called so before keeps its name.
- **Imports into an IMAP account uploaded mail that the server already had**
  when a sync ran at the same time, when mail had come to the server since the
  last sync, or when it had been read or moved on another device. Uploads now
  begin after a sync, and every message is looked for once more, here and on
  the server. Mail that 1.5.0 uploaded twice stays: metomail deletes nothing by
  itself.
- Imports into an IMAP account: a message that was going up while the account
  got another mail server was taken for being on the new one.
- Local archives: mail kept its place but lost its labels when it was moved
  while an import ran. The two take turns now, and the page says so when a
  sync waits for an import.
- A list, a conversation or an import could fail ("invalid JSON") when it read
  the search index while a sync changed it. It reads again now.
- An account whose search index was being made at the very moment metomail was
  killed could never be used again, not even after a restart. If you have one
  that broke this way: stop metomail, delete `mail/<account>/.notmuch` in the
  data folder and start it again.
- Local archives: a folder with a very long path, or a file with a name that
  the folder it moved to had already, stopped every change that came after it.
- Imports: messages whose lines end as on old Macs were taken for one another,
  so that all but the first were called "already there". In a local archive,
  messages with neither sender, recipient nor subject are named and left out;
  they were stored, but nothing could show them.
- Uploads: when the connection broke before the server's answer, a message
  could go up twice; a server that refuses to search for a message no longer
  makes the whole import fail; and an Undo pressed during the uploads no
  longer goes out before the change it undoes.
- A Tuta export with a message or a folder beside it, or above the folder it is
  in, could not be imported ("list index out of range").
- The inbox of a backup became a folder of its own ("INBOX_", or the name of
  the directory) when Sent, Drafts, Trash and Spam were missing, had names
  metomail does not know, or were inside another folder.
- In a backup of several mailboxes, the mail of a user called like a folder
  ("spam", "trash", "inbox") could go to the account's spam, trash or inbox.
- "Work" and a "Work" inside the inbox became one folder, and the inbox and the
  Gmail folders of a backup made by mbsync with "SubFolders Legacy" were not
  recognised.
- Messages in files named like a mail server's index files ("dovecot…") were
  left out without a word, and files stored in several compressed parts were
  cut after the first.
- Read and starred state is kept when something follows it in a file's name, as
  in copies ("…:2,FS (1)"), and when a copy over SMB replaced the colon in it.
- `~/Maildir/<account>/INBOX`, as many guides for mbsync have it, is read as
  the mailbox of that account, not as folders below its name.
- Folders with an `&` and a later `-` in their names ("Invoices & Receipts -
  2024") lost the part between them.
- "All mail is in" is no longer said after the account got another mail server,
  when an upload lost its file, of mail that nothing can find again, or when
  all that is there is another mail with the same Message-ID; and an
  import beside a sync no longer says that mail was deleted here when it was
  only read. While an import runs, the mail server cannot be changed.
- A folder called "KUKA" is no longer taken for the trash, and the Greek
  "Κάδος" is.

## [1.5.0] - 2026-12-25

Tuta mail and old Maildir backups can now be brought into metomail.

### Added

- Local archives: accounts with no mail server, for Tuta (which offers no
  IMAP) and for mail of servers that are gone. Archive, move, delete and
  undo work on the archive's own Maildir, through the same queue and rules
  as on a server. Adding a Tuta address offers one.
- Importing Tuta's mail export (folders of `.eml` files, with the name of the
  inbox known in 20 languages, and of Sent, Trash and so on in fewer) and
  Maildir backups
  (Maildir++, Courier's `INBOX.` folders, folders in folders, modified UTF-7
  names; read, starred and answered state kept), from **Settings → Accounts →
  Import mail** (from the import folder, `METOMAIL_IMPORT_DIR`, only) and with
  `metomail import` ([docs/import.md](docs/import.md)). Into a local archive
  the mail is stored at once; into an IMAP account it is uploaded to the
  server, keeping the day each message arrived, while new mail and your own
  changes go first. The mailbox is found at any depth of a backup, and what
  cannot be read is named; metomail says "all mail is in" only when it is.
  Importing again adds nothing twice, and mail deleted after an import does
  not come back. (Both by Özcan Oğuz)

### Changed

- Queued server changes are applied in full on each sync instead of the
  first 500.
- Messages the mail server keeps refusing (a Sent copy, an imported message)
  are counted in Settings → Accounts, and what an account's server never took
  is moved to `<data>/unfiled/` when the account is removed. Until now it was
  kept in the account's directory without a word, and deleted with it.

### Fixed

- A folder that exists on the server only as the parent of others, or whose
  name contains `%` or `*`, is created before mail is moved or filed there.
- Removing an account and keeping its mail, then adding another one that gets
  the same id (`me@example.com`, `me@example.org`), no longer hands the kept
  mail to the new account.

## [1.4.2] - 2026-12-21

Sent, Trash and the other special folders on many more servers.

### Fixed

- Folder names of many servers were not understood. The Sent, Drafts, Trash,
  Spam and Archive views were empty, and mail could not be moved out of or into
  such folders, where the server
  - has names that are not plain ASCII ("Gönderilmiş Öğeler", "Envoyés"), or
  - keeps every folder below INBOX, as Courier and most shared hosting
    (cPanel) do.

  A Gmail account whose All Mail is called "Tüm Postalar", say, only ever
  showed its inbox: the rest is downloaded now, as is the Sent folder of a
  Gmail account that calls it "Messages envoyés". Everywhere else the mail was
  here already, and the next sync puts it in its place.

## [1.4.1] - 2026-12-21

Tighter limits for agents, and a first download that fills in as it goes.

### Security

- The HTTP API is a permission of its own for agent tokens, off by default
  (**Also the HTTP API** in Settings → Agents). In 1.4.0 any token reached
  it with its scopes, which is more than its MCP tools do: a read token could
  download raw messages and attachments, a send token could send
  attachments. Without the permission a token reaches `/mcp` only. Tokens
  made with 1.4.0 keep working over MCP; one that scripts the HTTP API needs
  to be made again with the box ticked.
- Agents send to at most 20 people a message and 50 people an hour per token,
  over MCP and the HTTP API together (`METOMAIL_AGENT_RECIPIENTS_PER_HOUR`;
  `0` keeps agents from sending). In 1.4.0 nothing slowed an agent allowed to
  send. Your own sending is not limited.
- `read_conversation` and the snippets of `search_mail` no longer pass on the
  content of a text file that a mail program marked "inline" (Apple Mail
  does): it is named, like any attachment. The rest of the text reads as in
  the web reader, a mail forwarded inline with its own sender.

### Fixed

- The first download of a large mailbox shows mail as it arrives. The inbox
  stayed empty and the progress at "0 new" until mbsync had finished
  everything, which for tens of thousands of messages takes hours: isync
  reports its progress only to a terminal, so metomail never saw any and
  never indexed in between. During a first download it now indexes every 30
  seconds while mbsync runs, and counts what it indexed as progress. Later
  syncs index between mbsync runs, as before: indexing while mbsync renames
  files could drop a message, with its labels, from the index. (Özcan Oğuz)
- A file without a name whose mail program wrote `ATTACHMENT` in capitals
  appears in the message's file list.

## [1.4.0] - 2026-12-20

AI agents can now use your mail through metomail, with a token per agent and
permissions you choose.

### Added

- An MCP endpoint at `/mcp` for Claude Code, Codex and other MCP clients
  ([docs/agents.md](docs/agents.md)). Tools: `list_accounts`, `search_mail`
  (Gmail's syntax, on the local index), `read_conversation`, `list_labels`;
  with permission `update_conversations`, `apply_labels`, `create_draft`
  and `send_message`. Every tool result built from mail says it is data
  written by others, and the server's instructions tell the agent to act
  only on what the user asked and to prefer drafts.
- Agent tokens in **Settings → Agents**: one per agent, shown once, stored as
  a SHA-256, with an expiry (30 days, 90, a year or never) and a last-used
  date; revoking ends access with the next request. Creating one takes the
  login password, and changing the password revokes them all. Search and
  read are always allowed; organize, drafts and send are separate
  permissions, send off by default. No token can delete forever, change
  settings or accounts, or manage tokens. The same token works on a listed
  set of HTTP API endpoints for scripts.
- Drafts on the server: an agent's drafts are saved to the account's Drafts
  folder over IMAP, and **Edit draft** opens a saved draft in the editor
  (on accounts that can send), with its attachments; once it is sent, the
  draft goes to Trash.
- The source of the metomail.com site (`site/`), built into a static
  `_site/` by `scripts/build-site` from the README's own screenshots and
  figures, and published to https://metomail.com by GitHub Pages
  (`.github/workflows/site.yml`) on each push to `main`.
- Browser tests for getting around the mailbox (`tests/e2e/specs/navigation.spec.ts`):
  the keyboard shortcuts, Back and Forward between views and out of a
  conversation, a reload, the label picker, and the phone's drawer; and for
  agents (`agents.spec.ts`): a token from Settings used over MCP, and an
  agent's draft continued and sent by a person.

### Changed

- The README shows how metomail works with figures: at-a-glance numbers, an
  architecture diagram, the path of an archive action, a screenshot tour and
  two charts. Every figure has a light and a dark version and is drawn by
  `scripts/readme-graphics` from measured numbers named in that script.
- The mailbox is no longer one 650-line component in `App.tsx`: its state
  and handlers are hooks in `frontend/src/mailbox/`, next to its header,
  toolbar, toast and menus. No change in behaviour; `docs/architecture.md`
  maps the modules.

### Fixed

- Primary buttons (Send, Sign in, Create token…) and calendar dates had white
  text on light blue (2.1:1) in dark mode, and with the theme on auto they
  did not follow the system's dark mode at all.
- On phones the Settings tabs did not fit: Security was cut off and the
  strip could shrink to a sliver; the tabs now scroll sideways.

## [1.3.0] - 2026-12-18

This release comes from a round of testing in a real browser with real-world
HTML mail. Until now the tests ran the backend against a real IMAP server and
the UI in a simulated DOM, so layout bugs went unseen.

### Security

- The sign-in lockout could be bypassed by sending a new X-Forwarded-For with
  each guess: the Docker gateway is a trusted proxy, so every direct client
  arrived from it. Failed sign-ins are now also capped for all clients
  together (30 in 5 minutes, logged); signed-in sessions keep working.

### Fixed

- Opening a message could make the page grow forever: the message frame was
  sized to its content plus 4 px and every resize measured again, and mail
  using `100vh` or `height:100%` grew about 1000 px a second. Frames are now
  measured once per message and pane width; long and full-screen HTML mail
  shows in full without an inner scrollbar.
- Dark theme: mail with its own dark-mode styles turned white on the white
  message frame, and links in plain-text mail were dark blue on dark grey.
- The attachment list was sometimes empty on the first open of an unread
  message (marking it read renamed the file while it was read). Threads with
  a Latin-1 part failed to open, emails forwarded inline were invisible, and
  wide newsletters are scaled to fit a phone.
- `e` could archive the conversation above the open one when new mail had
  arrived, because the open conversation was found by its list position.
- Paging after an action skipped as many conversations as the action had
  removed. The list now keeps its scroll position and its toolbar, Back
  returns to the previous view instead of leaving the app, shortcuts work
  after ticking a checkbox, labels can be set from the message view, long
  label chips no longer squeeze the subject, and the list fills in during the
  first sync.
- A slow SMTP server could receive a message twice: metomail gave up after
  20 seconds (RFC 5321 allows 10 minutes), the server delivered anyway and a
  retry delivered again. Sending now waits, and an unanswered send says it
  may have gone out.
- Files picked after typing in a reply were not attached; lines starting with
  "From " arrived as ">From"; display names were dropped on the wire and in
  Sent; forwards lost their inline images; pasted address lists with
  semicolons or line breaks were refused; a signature got a second "-- "
  line; Send could end up off screen in short windows.
- The installer stopped without a word when it had a question and no
  terminal, and an update or `--purge` without `--volume` used
  `metomail-data` instead of the container's own volume.
- Adding an account names the server and the setting to change after a TLS,
  port or DNS mistake, and the error scrolls into view.

### Added

- Settings and Sign out on the screen shown before the first account.
- A browser end-to-end suite (`tests/e2e`, Playwright) that runs the main
  flows and checks 21 real-world HTML mail shapes at phone and desktop width
  for unbounded growth, sideways overflow, clipped content and console
  errors. CI runs it on every push.
- GitLab CI (`.gitlab-ci.yml`) with the same checks and a tag-triggered
  release to the GitLab container registry. Not yet run on a GitLab instance.

### Changed

- The README and docs are rewritten and host-neutral; new screenshots.

## [1.2.0] - 2026-12-12

### Fixed

- No attachment was ever sent: the upload check named the wrong class, so
  every file (also the ones Forward attaches) was dropped while the message
  went out and the UI said "Message sent". Present since 1.0.0.
- One recipient whose name held an @, a comma or brackets (as recipient
  suggestions wrote them, unquoted) made the server drop the whole Cc or Bcc
  list and send anyway. Every entry is now read on its own and an unreadable
  one is an error; suggestions quote such names.
- Recipients the server refused while taking the others were reported as
  sent; the confirmation now names them.
- Replying to or forwarding an HTML-only message quoted nothing. Replies
  carry the whole References chain (they had the parent alone), go to every
  Reply-To address, and a reply to your own sent message goes to its
  recipients instead of yourself.
- Forward could send before the original's attachments had downloaded, and
  left out the ones that failed without a word. Send now waits, and what
  could not be attached is said.
- An email attached to an email could not be seen, downloaded or forwarded,
  and one you attached went out in an encoding RFC 2046 forbids. Files inside
  an attached email are not forwarded a second time.
- Ctrl+Enter during a send sent the message twice; Discard on a reply or
  forward kept its draft; two forwards with the same subject shared a draft.
- A reply or forward started while another message was open was mixed into
  it (the new recipients and threading with the old text and files). One
  message is written at a time now: the open one stays until it is sent or
  closed, and closing keeps its draft.
- A reply longer than 1 MB was refused; non-text values in the send request
  and addresses with accented letters before the @ ended in a server error
  instead of a message saying what is wrong. Message bodies go out 7-bit
  (quoted-printable when needed) instead of undeclared 8-bit. Domains with
  ß or ς, which the IDNA conversion available would send to a different
  domain, are refused instead.
- mbsync expunged, on the next sync and for good, every message another mail
  client had only flagged as deleted (some clients delete that way and keep
  the message recoverable until they expunge). metomail makes its own
  deletions on the server, so mbsync now expunges only the local copy. Such a
  message is hidden in metomail; undeleting it elsewhere does not bring it
  back here yet, but it stays on the server.
- Undo pressed right after a trash, spam or move in a folder view, before the
  next sync, did nothing: the message stayed in Trash. It now always puts the
  messages back. On non-Gmail accounts, Undo in a search returns each message
  to the folder it came from instead of the Inbox.
- A Sent copy is filed once, also when its upload ran again after a crash or
  after a reply lost to a timeout (it was filed twice).
- A sync in which some folders or messages failed now shows a warning next to
  the account and in Settings; before, it showed nothing.
- Conversation counts on big mailboxes run at most one per view and two at a
  time in the background; every list load used to start another one.
- Undo right after archiving, on a server without an Archive folder, did
  nothing until the folder metomail creates for it existed.
- The list toolbar offers Move to Inbox for conversations outside the Inbox
  and Restore to Inbox in Trash, like the conversation view. Archive was the
  only choice, and in Archive or a search it did nothing. Neither offers Move
  to Inbox in Sent or Drafts, where it moved your own mail out of them.
- The label picker says that labels stay in metomail on servers that have no
  labels (everything but Gmail), and the README no longer says they sync.
- On servers without MOVE and UIDPLUS, a move or deletion also expunged
  every message another mail client had flagged as deleted in that folder.
  Their flags are now set aside for the expunge and put back, also when
  that fails halfway.
- Phones can act on several conversations: a long press selects one, taps
  then select or clear more, and the toolbar shows the actions and a way out.
  The checkboxes were hidden on narrow screens with nothing in their place.
  A selection also survives the list refresh after each sync and actions
  that keep the conversations listed (mark as read, labels), as in Gmail.

### Changed

- The log line for changes applied on the server names their kinds and
  counts (never the messages), so it shows which paths ran against the real
  server.
- docs/search.md explains why a reply you send does not move a conversation
  up in the Inbox, as it does in Gmail.

## [1.1.0] - 2026-12-08

### Added

- One-command installer for Linux, macOS and Windows (`install.sh`,
  `install.ps1`, attached to every release): finds or installs a container
  runtime (Docker or Podman), starts metomail on 127.0.0.1 and opens the
  browser with the setup code filled in; run again to update. See
  [docs/install.md](docs/install.md).
- `metomail setup-code` prints the one-time setup code, which now survives
  restarts until a password is chosen.
- Recipient suggestions in To, Cc and Bcc: people you write to first, then
  people who write to you.
- Server settings can be changed after an account was added, and sending
  (SMTP) added or turned off; SMTP logins are checked before they are saved.
  Without SMTP the sidebar says "Set up sending" instead of hiding Compose.
- Undo puts messages back in the folder they were taken from, and Move can
  be undone.
- Links in plain-text mail are clickable.
- Experimental: sign in with Google (OAuth 2.0, SASL XOAUTH2) for Gmail and Google
  Workspace accounts, as an alternative to app passwords, for syncing
  (mbsync), server-side changes (IMAP) and sending (SMTP). You bring your own
  "Desktop app" OAuth client, entered in Settings or set with
  `METOMAIL_GOOGLE_CLIENT_ID` / `METOMAIL_GOOGLE_CLIENT_SECRET`; see
  [docs/oauth.md](docs/oauth.md). Opened on localhost (or through an SSH
  tunnel), Google returns to metomail by itself; behind a reverse proxy you
  paste the address Google ends on. PKCE throughout. Not yet run against
  Google itself; app passwords remain the default.
- Existing Gmail accounts can switch between an app password and Google
  sign-in in Settings, keeping their mail and sync state.
- Access tokens are refreshed shortly before they expire. A revoked or expired
  sign-in shows as a sign-in error with a "Sign in again" button, like a wrong
  password does.

### Changed

- The container image runs Python 3.15 (tested on 3.11 and 3.15) and
  includes Cyrus SASL's XOAUTH2 plugin (`libsasl2-modules-kdexoauth2`);
  installations outside Docker need it for Google sign-in.
- List dates are shown in your own time zone and locale (they were in the
  server's, usually UTC).
- A failed sign-in shows what the mail server said.

### Fixed

- Archive, trash and delete reached the server only for messages the
  server's search could find by Message-ID: messages without one, with one
  containing spaces, or with raw 8-bit bytes were changed locally and moved
  back by the next sync. They are found by their IMAP UID now.
- A folder or account named like an error ("Budget exceeded", "Login
  failed") put the account into a six-hour rate-limit backoff or reported a
  wrong password; an unreachable server (DNS, refused, TLS) stopped mail
  without an error.
- Network failures in the middle of a queued server change used up its
  retries (five outages dropped archives and trashes); imaplib errors
  stopped the whole sync; a refused Sent copy was deleted; large uploads
  timed out on slow connections.
- Hostile messages could use unbounded memory (one inline image referenced
  thousands of times), quadratic CPU (crafted HTML in previews) or overflow
  the stack (very long reply chains, deeply nested MIME).
- Parallel password guesses bypassed the login lockout; request bodies had
  no size limit.
- Keyboard shortcuts acted behind open dialogs, and Enter on a focused
  button opened a conversation; a half-written reply or forward was lost on
  Escape; a Settings switch submitted the form; dark-theme previews and
  light-theme labels had too little contrast; icon names were read out as
  text by screen readers; list rows and collapsed messages could not be
  reached by keyboard.
- The sync stream outlived a sign-out; an interrupted account deletion left
  its credentials behind; a full disk left a partial Sent spool file.

## [1.0.0] - 2026-12-07

First public release. metomail was developed privately before this; this
release is a rewrite of that work around accounts that are set up in the
browser and work with any IMAP server.

### Added

- Web setup: a one-time setup code from the server log protects choosing the
  first password; accounts are added in the browser with provider presets,
  server guesses and a live connection test that names what went wrong.
- Multiple accounts, each with its own Maildir and search index, and an
  account switcher.
- Any IMAP server. Folder roles come from RFC 6154 SPECIAL-USE flags, with
  name-based fallbacks; Gmail's All Mail and label model are handled
  natively.
- Two-way sync of archive, trash, spam, move-to-folder, read, starred and
  replied state; changes reach the server within seconds of the action, and
  changes made on other devices come back. Moves and deletions are made on
  the server first, as single IMAP operations, so a server that refuses a
  copy can never be left without the original.
- When several copies of a message exist (mail to yourself, or a sender
  reusing a Message-ID), actions touch only the copy in the folder you are
  looking at, and say so when the choice is ambiguous.
- Gmail labels imported incrementally (CONDSTORE), so label changes made in
  Gmail appear here, and labels added here are written back. The Inbox is
  read from its label rather than downloaded twice, and checked against
  Gmail in full once a day; during a new account's first download it is
  mirrored as well, so the inbox shows up before All Mail has finished.
- Multi-select with bulk actions, undo, a label picker and Gmail keyboard
  shortcuts (`?` lists them).
- Search in Gmail syntax with a tokenizing translator; spam and trash are left
  out unless asked for; unsupported operators are reported.
- Remote images blocked by a Content-Security-Policy inside the message frame,
  with per-sender and per-domain allow lists.
- Optional translation through a LibreTranslate-compatible server.
- Sent mail filed in the Sent folder for providers that do not do it
  themselves; per-account signatures.
- One container image for amd64 and arm64; configuration by environment
  variables; all state in one data volume.

[Unreleased]: https://github.com/merttokgozoglu/metomail/compare/v1.3.0...HEAD
[1.3.0]: https://github.com/merttokgozoglu/metomail/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/merttokgozoglu/metomail/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/merttokgozoglu/metomail/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/merttokgozoglu/metomail/releases/tag/v1.0.0
