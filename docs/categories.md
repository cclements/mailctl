# Categories

Apple Mail sorts inbox mail into four categories: Primary,
Transactions, Updates and Promotions. MailCTL reports what Mail
decided. It never assigns or guesses a category.

How these values were established is in
[NOTES-FOR-BUILDERS.md](../NOTES-FOR-BUILDERS.md).

## The `category` object

Every message row carries `category`, except at `--fields minimal`:

```json
"category": {
  "type": "transactions",
  "subtype": "transaction",
  "state": "model",
  "effective": "transactions",
  "model": "transactions",
  "highImpact": true,
  "modelVersion": 3
}
```

| Field | Meaning |
| --- | --- |
| `type` | `primary`, `transactions`, `updates`, `promotions`, or `null` when Mail has not categorized the message |
| `subtype` | A finer label within the type, or `null`. See the table below |
| `state` | `uncategorized`, `temporary` (Mail has categorized the message for now and may change it) or `model` |
| `effective`, `model` | Always the same value as `type` |
| `highImpact` | Mail's high-impact mark. The row repeats it as `highImpact` |
| `modelVersion` | The version of Mail's model that categorized the message |
| `warnings` | Present only as `["category_pairing_unexpected"]`, when the type and subtype do not go together as in the table below. MailCTL reports both as Mail stored them |

MailCTL reads the category Mail's model assigned. It does not yet
report when you have moved a sender to another category in Mail, so
such mail can show a different category here than in Mail.

If Mail uses a code MailCTL does not know, `type`, `subtype`,
`effective` and `model` hold an object such as
`{"code": 9, "name": null}` in place of a string.

Time-sensitive is not part of `category`. It is `timeSensitive` on the
row. Mail sets and clears that mark itself, and MailCTL reports what
Mail has now.

## Types and subtypes

| Code | `type` | In Mail |
| --- | --- | --- |
| 0 | `primary` | Primary |
| 1 | `transactions` | Transactions |
| 2 | `updates` | Updates |
| 3 | `promotions` | Promotions |
| none | `null` | Shown only under All Mail |

| Code | `subtype` | Belongs to |
| --- | --- | --- |
| 0 | `unknown` | `primary` |
| 1 | `personal` | `primary` |
| 2 | `promotions` | `promotions` |
| 3 | `social` | `updates` |
| 4 | `transaction` | `transactions` |
| 5 | `news` | `updates` |
| 6 | `others` | `updates` |
| 7 | `unsupported_language` | `primary` |
| 8 | `system_account` | `updates` |

## The category lists

Mail describes its own rule this way: "When a message in Transactions,
Updates, or Promotions includes time-sensitive information, it will
also appear in Primary." MailCTL's lists follow it.

| List | Inbox messages that are |
| --- | --- |
| `primary` | In Primary, or time-sensitive in any category |
| `transactions`, `updates`, `promotions` | In that category |
| `uncategorized` | Not categorized by Mail |
| `inbox` | All of the above |

Deleted messages are left out of every list.

A message is in the inbox when it is stored there, or, on a Gmail
account, when it carries the Inbox label (Gmail stores it in All Mail).
`mailctl accounts` marks such accounts with `gmailLabelStores: true`.

Rows from `inbox`, `primary`, `urgent`, `high-impact`, `follow-up` and
`send-later` say why a message belongs in Primary:
`primaryReason: "category"` when its category is Primary, and
`primaryReason: "time-sensitive"` when it is there only because Mail
marked it time-sensitive. A Primary message that is also time-sensitive
says `category`. Rows from `transactions`, `updates`, `promotions`,
`recent` and `search` do not carry the field.

## The `categories` command

`mailctl categories` counts messages per category:

```json
{
  "status": "ok",
  "total": 12,
  "uncategorized": 7,
  "categories": [
    {"type": "primary", "code": 0, "count": 3, "highImpact": 0, "temporary": 0,
     "subtypes": [{"subtype": "personal", "code": 1, "count": 1},
                  {"subtype": null, "code": null, "count": 2}]},
    {"type": "transactions", "code": 1, "count": 2, "highImpact": 1, "temporary": 0,
     "subtypes": [{"subtype": "transaction", "code": 4, "count": 2}]}
  ],
  "lastSeen": []
}
```

- It counts the inboxes. `--mailbox` or `--all-mailboxes` counts
  elsewhere, and `--account`, `--unread` and `--since` narrow the
  count. `mailctl stats` counts every mailbox, so its category numbers
  are larger.
- A category with no messages is left out of `categories`.
- `highImpact` and `temporary` are how many of the category's messages
  carry that mark or state.
- `lastSeen[]` holds two times Mail keeps for each category in each
  inbox, as `{mailbox, category, categoryCode, lastSeen,
  lastSeenDisplay}`. MailCTL passes them on as Mail stores them.
- The result also has `scope` and `meta`, as a
  [list result](commands.md#list-results) does.
