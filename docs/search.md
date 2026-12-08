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

Native notmuch prefixes work too: `tag:`, `folder:`, `path:`, `thread:`,
`id:`, `mimetype:`, `date:2024-01..2024-03`.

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
