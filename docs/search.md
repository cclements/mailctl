# Search

`mailctl search QUERY` finds messages by words and filters. It looks in
every mailbox and leaves out deleted messages. It returns the
[list result](commands.md#list-results) and takes the
[list options](commands.md#list-options), plus `--body` and
`--body-limit N`. `--all-mailboxes` has no effect: search already
covers every mailbox.

```bash
mailctl search "from:billing@example.test after:2026-09-01 is:unread" --json
mailctl search "category:transactions has:attachment" --json
mailctl search "is:urgent -category:promotions" --json
mailctl search "label:INBOX newer-than:7d is:high-impact" --json
mailctl search invoice --body --body-limit 200 --json
```

## How a query is read

- A word matches any part of the subject: `invoic` finds "Invoice". Words do not search senders or message text; use a
  filter or `--body` for those.
- Letter case is ignored for A to Z only, in words and in filters: Mail's
  database does not fold other letters, so `città` does not find
  "CITTÀ". `--body` matches message text in any letter case.
- Every term must match. There is no OR: `widget OR hello` looks for
  the word "OR" as well.
- `"quoted words"` are one term.
- `-` before a term excludes it: `-newsletter`, `-category:promotions`.
  When the query starts with `-`, put `--` before it:
  `mailctl search --json -- "-newsletter"`.
- A word with a colon that is not a filter is an error, not text. That
  includes `re: hello`, a URL and `10:30`. Quote it inside the query:
  `mailctl search '"re: hello"'`.
- An empty query lists every message.

Results can differ from the search field in Mail, which also searches
message text.

## Filters

```text
from:  sender:  to:  cc:  subject:  filename:
account:  mailbox:  in:  label:
category:primary|transactions|updates|promotions|uncategorized
subcategory:personal|promotions|social|transaction|news|others|unsupported_language|system_account|unknown
is:unread|read|flagged|vip|urgent|time-sensitive|high-impact|temporary|uncategorized|draft|answered|forwarded|junk
has:attachment|link|summary|ics|unsubscribe
before:  after:  on:           2026-09-01
newer-than:  older-than:       7d, 2w, 1m
larger:  smaller:              500k, 2m
```

| Filter | Matches |
| --- | --- |
| `from:`, `sender:` | The same filter: part of the sender's address or name |
| `to:`, `cc:` | Part of a recipient's address or name. There is no `bcc:` |
| `subject:`, `filename:` | Part of the subject, or of an attachment's name |
| `account:` | An account's name, id or address |
| `mailbox:`, `in:` | The same filter: messages stored in the mailbox, or carrying it as a Gmail label. Takes a role, name, URL or id |
| `label:` | Only messages that carry the mailbox as a Gmail label |
| `before:`, `after:`, `on:` | Local days, written `YYYY-MM-DD` with the zeros. `after:` includes the day named; `before:` does not |
| `newer-than:`, `older-than:` | A number and `d`, `w` or `m` (30 days). No hours or years |
| `larger:`, `smaller:` | A size in bytes, or with `k`, `m`, `g` (thousands) or `kib`, `mib`, `gib` (1024s) |
| `is:urgent`, `is:time-sensitive` | The same filter |
| `is:junk`, `is:draft` | Marked so by Mail, or stored in a Junk or Drafts mailbox |
| `has:link` | Mail recorded a link preview for the message. Not any URL in its text: `mailctl links ID` can list URLs for a message this does not match |
| `has:ics` | Mail recorded a calendar event for the message |
| `has:unsubscribe` | The message has an unsubscribe header, even one Mail could not use |
| `has:summary` | Mail stored a summary for the message. `mailctl summaries` lists the Apple Intelligence ones |

[categories.md](categories.md) explains the category and subcategory
values.

A filter or value MailCTL does not know is an error, exit 2, and
`details.token` names it:

```json
{"status": "error", "code": "invalid_query", "message": "unknown token: foo", "details": {"token": "foo:bar"}}
```

Two cases do not raise an error:

- `mailbox:`, `in:` or `label:` with a name that matches no mailbox
  returns no messages, and `warnings` carries `mailbox_unmatched:<name>`.
  `in:inbox` also names each account whose inbox MailCTL cannot
  recognize, as `inbox_unknown:<account name>`. (The `--mailbox` option and `account:` report an
  unknown name as a `usage` error.)
- A filter that this version of Mail's database cannot answer is
  skipped. The search runs without it, so it returns more than you
  asked for, and `warnings` carries `predicate_disabled:<filter>`.

## Searching message text

`--body` looks for the words in message text instead of the subject.
Without a word in the query it does nothing.

- The filters and options narrow the list first. MailCTL then reads the
  newest `--body-limit` messages that pass them: 500 by default, at
  least 1, and never more than 500.
- An older message can therefore be missed with no error.
  `meta.bodyTruncated: true` is the sign: more messages passed the
  filters than were read, and `count` covers only the ones read. Without
  `--json`, a line under the results says so.
- `meta.bodyScanned` is how many messages MailCTL read.
- A message whose text Mail has not downloaded cannot match.
- A message MailCTL cannot read, such as one with a broken or hostile
  structure, is skipped instead of failing the search, and `warnings`
  carries `message_unreadable:<id>`.
- Each match gains `snippet`, about 160 characters around the first
  match. With `--threads` it is on the messages inside each thread.

`mailctl index build` makes an optional
[index](commands.md#index) that speeds this up. Search uses it only
while it is complete and up to date, and `meta.bodyIndex` says which
ran: `fts` for the index, `scan` for reading the messages directly. While
a build is unfinished, `warnings` carries `body_index_incomplete:<count>`.
The two differ in two ways:

- The index matches whole words. Reading directly matches any part of a
  word, so `--body invoic` finds "invoice" only without the index.
- Results from the index have no `snippet`, and `meta.bodyScanned` is 0.

If the index cannot be read, search reads the messages directly and
adds `body_index_unavailable` to `warnings`. That includes an index file
that is a link or is not MailCTL's own; `mailctl index drop`, then
`mailctl index build`, makes a fresh one.
