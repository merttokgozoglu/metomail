# Search syntax

metomail understands Gmail's search language and turns it into a
[notmuch](https://notmuchmail.org/doc/latest/man7/notmuch-search-terms.html)
query. Words are matched with stemming; quote a phrase for an exact match.

| You type | Finds |
|---|---|
| `invoice` | messages containing the word (and *invoices*, *invoiced*) |
| `"exact phrase"` | that phrase |
| `+word` | the word without stemming |
| `from:alice` `to:bob` `cc:` `bcc:` | sender and recipients (name or address) |
| `from:me` `to:me` | the current account's address |
| `subject:meeting` `subject:"weekly sync"` | words in the subject |
| `list:dev.example.org` | mailing-list messages (List-Id) |
| `deliveredto:` `rfc822msgid:` | Delivered-To header, Message-ID |
| `filename:pdf` `has:attachment` | attachments |
| `is:unread` `is:read` `is:starred` `is:important` | state |
| `in:inbox` `in:sent` `in:drafts` `in:spam` `in:trash` `in:archive` | where it is |
| `in:anywhere` | include Spam and Trash (excluded by default, as in Gmail) |
| `label:work` `label:"Cloud Providers"` | a label (or folder-derived tag) |
| `after:2024/01/31` `before:2024/12/31` | absolute dates |
| `newer_than:7d` `older_than:1y` | relative dates (`d`, `m`, `y`) |
| `larger:5M` `smaller:100K` `size:1M` | message size (see below) |
| `-term` | exclude |
| `a OR b`, `(a b)`, `{a b c}` | any of; grouping |
| `from:(alice OR bob)`, `-subject:{x y}` | the operator for each word of the group |
| `a NEAR/5 b`, `a ADJ/5 b` | at most five words apart, with `ADJ` in that order; not in attached documents |

Native notmuch prefixes work too: `tag:`, `folder:`, `path:`, `thread:`,
`id:`, `mimetype:`, `date:2024-01..2024-03`.

## Inside attached documents

Words and phrases are also looked for in the text of attached **PDF, Word,
Excel, PowerPoint and OpenDocument** files. A conversation that was found by one
has the file's name in its row, and opens with the message that it came with.
Everything can be combined as usual:
`invoice from:alice`, `"purchase order" -filename:pdf`, `contract newer_than:1y`.

- `subject:`, `from:` and the other operators look where they say, not in files.
- Stemming knows English only. In other languages, search for the beginning of
  the word: `fatura*` finds *faturası* and *faturalar*, too. Accents, capitals and
  the Turkish ı and i make no difference in files: `sisli` finds *ŞİŞLİ*, and
  `lodz` *Łódź*.
- In a spreadsheet, numbers are found as Excel stores them and not as it shows
  them: `1250.5`, and not `1,250.50 €`. Dates are numbers to it, so they are not
  found. What was typed into the fields of a PDF form is.
- What has no text cannot be found: scanned PDFs, which are pictures of text
  (metomail has no OCR), and files with a password. Not read are the formats from
  before 2007 (`.doc`, `.xls`, `.ppt`), attached text and CSV files, and what is
  inside an attached archive (`.zip`).
- Of one document, the first 2 million characters are searched (about 700 pages),
  of one message 24 MB of text; messages over 80 MB are left out.
- A search with many words that are each in thousands of documents is not looked
  for in documents, and the page says so. In quotes it is one phrase, and is.
- `c++` and `c#` are looked for in messages only.

metomail reads the documents after the first sync, the newest first, with the
lowest priority, and new ones after every sync. Until it is through, the
results say so. It stops while less than 1 GB is free on the disk, and says that
as well. **Settings → Accounts** shows how many documents can be searched, and how
many cannot and why. [METOMAIL_ATTACHMENT_SEARCH](configuration.md) turns it off.

It works on **Linux on x86-64 and arm64**, as in the Docker image on any computer.
Elsewhere the process that reads the documents cannot be locked up as it has to
be ([architecture](architecture.md#security-boundaries)), so none are read, and
Settings says so.

## What else to know

Operators with no local meaning (`has:drive`, `category:social`…) are ignored,
and the UI says which ones were.

**Size search** has no index in notmuch, so it checks the newest 50,000
matching message files. On larger mailboxes, combine it with another term
(`from:` or a date) for a complete answer; the result count is marked when
the limit was reached.

**Conversation order** and the date shown follow the newest message that
matches the view. A reply you send sits in Sent, so it does not move an Inbox
conversation up as it does in Gmail: ordering by whole conversations
(`thread:{…}`) took 5–10 seconds per page instead of under 100 ms on a mailbox
of a few hundred thousand messages.
