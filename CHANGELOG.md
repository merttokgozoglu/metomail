# Changelog

All notable changes to metomail are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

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

[Unreleased]: https://github.com/merttokgozoglu/metomail/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/merttokgozoglu/metomail/releases/tag/v1.0.0
