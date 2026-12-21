# Permissions

MailCTL reads Apple Mail's files and asks Apple Mail to make changes. Both
permissions belong to one signed app, **MailCTL Capability Host** (bundle ID
`net.macstories.mailctl.capability-host-2`). Terminal, scripts, and AI apps talk
to that app and need no permissions of their own.

## What is granted

| For | Permission | Granted to |
| --- | --- | --- |
| Reading mail | Choose Folders (macOS 27.3 and later) or Full Disk Access | MailCTL Capability Host |
| Changes (archive, move, flag, mark read, drafts, mailboxes, rules) | Automation for Mail | MailCTL Capability Host |
| AI apps, on this Mac or over Tailscale | none | – |

**Access to Mail's data** lets the host read `~/Library/Mail`,
`~/Library/Accounts`, and Mail's container
(`~/Library/Containers/com.apple.mail`). On macOS 27.3 and later you can grant
just those three folders with **Choose Folders**; on any macOS, **Full Disk
Access** grants them along with everything else. macOS grants either only by
hand, in System Settings → Privacy & Security. The host can open that pane for
you; it cannot grant anything. macOS applies the change only to a newly
started app, so restart the host afterwards (`mailctl permissions
restart-host`). [Installation](install.md#access-to-apple-mails-data) shows
what to click for each.

**Automation** lets the host ask Mail to make changes. macOS shows its prompt
during setup, or when you run `mailctl permissions automation` with Mail open.
Until you allow it, every change is refused and nothing in Mail is touched.
Reads don't need it. You can review it later in System Settings → Privacy &
Security → Automation, under **MailCTL Capability Host**.

Don't give either kind of access to Terminal, Python, or an AI app. It would work,
but every script that process starts would get the same access to all your
files. If an agent tells you to do it, ignore it and run `mailctl doctor`.

## What is never requested

| Permission | Why |
| --- | --- |
| Accessibility | MailCTL never drives Mail's windows, menus, or keyboard |
| Contacts | VIP names come from Mail's `VIPs.plist` |
| Calendars | `events` reads Mail's own database and the invitations inside messages |
| Reminders | Remind Me comes from Mail's own files |

## Commands

| Command | What it does |
| --- | --- |
| `mailctl permissions` (or `permissions status`) | Prints the state of both permissions: `Mail data: Choose Folders (...)`, `Mail data: Full Disk Access`, or what is missing. Exit code 1 unless the host can read all three folders. |
| `mailctl permissions full-disk-access` | Opens System Settings at Privacy & Security, prints the current state and how to grant access either way. It cannot grant it. |
| `mailctl permissions automation` | Shows the macOS prompt that lets the host control Mail, and waits up to 10 minutes for your answer. Open Mail first. Changes nothing in Mail. |
| `mailctl permissions restart-host` | Restarts the host. Needed after you change its access to Mail's data. |
| `mailctl permissions trash-junk [on\|off]` | Reports, or turns on or off, whether `move` and `archive --mailbox` may file mail into Trash or Junk, where Mail can erase it for good. Off unless you turn it on. This is a MailCTL setting, not a macOS permission, and no MCP tool can change it. |

Each prints a line or two of text, or JSON with `--json`.

`mailctl onboard` walks you through both permissions and proves that reading
works. [Setup](install.md#setup) lists its steps.

## Doctor

When something fails, run:

```bash
mailctl doctor --for-agent --json
```

Read `access.effective.ready`. If it is false, the top-level `fix` says what
to do. `capabilityHost.permissions.access` says how the host reaches Mail's
data (`folders`, `fullDiskAccess`, `partial` or `none`), and
`capabilityHost.permissions.folders` gives each folder's state; the
`mail_folders` check names any folder that is missing. Automation is reported
under `capabilityHost.permissions.automation` and in the `writes` block. `access.direct` is always reported as blocked;
ignore it.

Without `--json`, `mailctl doctor` prints one line per check and the same fix.

## Why only the host

Only Apple's own apps may talk to Mail's background service, so MailCTL reads
Mail's files instead and asks Mail itself to make changes. Those files are in
folders macOS protects, and one app has to hold the access to them.
MailCTL keeps it in a small signed app that does nothing else, so the programs
you run every day never hold it. See [SECURITY.md](../SECURITY.md) for what
that does and does not protect against.
