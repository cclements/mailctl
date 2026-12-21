# Design rules

MailCTL reads Apple Mail's data on this Mac and asks Mail to make changes.
These are the rules every change to MailCTL has to keep. How things work is
documented elsewhere: [commands](docs/commands.md), [search](docs/search.md),
[MCP](docs/mcp.md), [architecture](docs/architecture.md),
[installation](docs/install.md), and [security](SECURITY.md).

## Rules

1. **One app holds the permissions.** Only MailCTL Capability Host has Full
   Disk Access and Automation. It reads mail and sends Apple Events to Mail,
   and does nothing else: no network, no shell, no program a caller chose.
2. **Reads never change Mail's data.** Open Mail's database read-only. Never
   write to it, and never make Mail download anything.
3. **Changes go through Mail.** The host asks Mail with an Apple Event and Mail
   makes the change. Nothing sends mail; the draft commands save and stop.
4. **An uncertain result is not a success.** Report whether Mail accepted a
   change and whether reading it back confirmed it. Never report an uncertain
   result as done, and never retry one blindly: a retried draft is a second
   draft.
5. **Destructive changes need a decision first.** Each one needs the
   maintainer's approval and a design that previews the exact targets, then
   applies, then verifies.
6. **Mail's database changes between macOS versions.** Treat optional columns
   as optional, pass unknown values through, and mark a guess as a guess. The
   evidence goes in [NOTES-FOR-BUILDERS.md](NOTES-FOR-BUILDERS.md).
7. **MailCTL reads Mail's categories.** It never classifies mail itself. See
   [categories](docs/categories.md).
8. **Docs and code change together.** Do not add a command or an MCP tool
   without updating its guide and [SKILL.md](SKILL.md). Docs say `mailctl`,
   not its aliases. The command lists in `mailctl/capability_policy.py` and in
   the host's `HostProtocol.swift` must match.
9. **Keep the signing certificate stable.** macOS ties permissions to it.
   Never copy or re-sign the installed app to repair it; reinstall.
10. **Say what a number measured.** A speed measurement names the Mac, the
    size of the mail store, whether caches were warm, and whether it timed raw
    SQL or the whole command. The docs promise no speeds.
11. **No real mail in the repo.** Tests use synthetic mail stores. Keep mail
    contents, account identifiers, tokens, and certificates out of tests,
    logs, and pull requests.

## What MailCTL does not do

MailCTL does not send mail, edit Mail's files, run AppleScript, or drive
Mail's windows. It does not connect to mail servers, and it never reads the
passwords Mail and `accountsd` keep. It does not manage calendars or
reproduce Apple's categorization.
