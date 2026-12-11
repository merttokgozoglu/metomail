# Changelog

All notable changes to metomail are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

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

[Unreleased]: https://github.com/merttokgozoglu/metomail/compare/v1.2.0...HEAD
[1.2.0]: https://github.com/merttokgozoglu/metomail/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/merttokgozoglu/metomail/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/merttokgozoglu/metomail/releases/tag/v1.0.0
