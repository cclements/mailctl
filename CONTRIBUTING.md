# Contributing

MailCTL's source is at [viticci/mailctl](https://github.com/viticci/mailctl).
Use a branch and a pull request for changes.

## Design rules

Read [PLAN.md](PLAN.md) first. It is a short list of rules every change has to
keep. [docs/architecture.md](docs/architecture.md) explains how the pieces fit,
and [NOTES-FOR-BUILDERS.md](NOTES-FOR-BUILDERS.md) records how Apple Mail
stores its data and how that was found.

## Development

You need macOS 26 or later, Python 3.11 or later, and Apple's Command Line
Tools to build the host.

With [uv](https://docs.astral.sh/uv/) installed:

```bash
uv run --group dev pytest
swift build --package-path native
swift test --package-path native
```

Or use a virtual environment. `python3` must be 3.11 or later; check with
`python3 --version`.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e . pytest
.venv/bin/python -m pytest
```

Unit tests create synthetic mail stores and mock every change. They need no
Full Disk Access and touch no real messages. Never copy real Mail files,
message headers, or signing credentials into tests or pull requests.

`swift build` only checks that the host compiles. The binary it makes refuses
every read with "not a packaged build": the host runs the read engine only
from the archive whose SHA-256 the build compiles into it, and the checkout
leaves that digest empty. `scripts/build_distribution.py` fills it in a
temporary copy of the package. To run your changes, install them.

A from-source install does not protect Full Disk Access, or the root step of
a later install, from other processes running as you. Any of them can sign an
app with your local MailCTL key. The installer pins the root step and the
installed app to the exact build's certificate and code hash, which limits
this but does not remove it. See [SECURITY.md](SECURITY.md).

`swift test` runs the host's decisions that need no Mail: what a failed
change may say about its outcome (`WriteOutcome.swift`). It sends no Apple
Event. It needs Xcode, not only the Command Line Tools. When you change what
the host does after a failure, put the decision in a function there and test
it, because the code around it can only be checked against a real Mail.

## Installed checks

Build your checkout and install it:

```bash
./install.sh --from-source --bootstrap
```

This replaces your everyday MailCTL, because there is one host per user
account. Without `--from-source`, `./install.sh` installs the published
release, not your checkout. [Installation](docs/install.md) has the details.

Once the host has Full Disk Access, run:

```bash
mailctl doctor --for-agent --json
python3 tests/live/live_smoke.py --json
bash scripts/check_host_regressions.sh
```

The smoke check reads through the installed host and tries invalid read
arguments. It changes no messages and does not open Mail's database itself. An
empty inbox skips the checks that need a message. A missing host reports
`skipped`, which is not a pass.

The regression script checks the installed app's signature, how the background
services are scheduled, and that status requests are answered during a read.
It reports checks it could not run as skipped. If the app is not in
`~/Applications`, set `MAILCTL_HOST_APP` to its path.

Passing unit tests and a clean build do not replace these checks.

Test real changes only on messages or drafts you chose for the purpose. Note
the state before, verify the change, and put it back where you can.

## Pull requests

- Keep command names and JSON formats compatible unless a change is agreed.
- Update the docs and the changelog when behavior changes.
- Keep the four copies of the skill identical: `SKILL.md`,
  `skills/mailctl/SKILL.md`, `plugins/claude-code/skills/mailctl/SKILL.md`,
  and `mailctl/skills/mailctl/SKILL.md`, which the MCP server serves.
  Tests check this.
- Include test results, and say which checks passed, failed, or were skipped.
- Keep mail contents, account identifiers, tokens, and certificates out of
  reports.

Linking the skill into an agent's skills folder is described in
[Agent skill (by hand)](docs/install.md#agent-skill-by-hand). The installer
does not do it.

## Releases

Only the maintainer can build a release: the build checks for the MacStories
Developer ID (team `4W35M4UN6R`) and fails with any other certificate. To run
your own build, use `./install.sh --from-source`.

Before building, set the new version in four places:

- `mailctl/__init__.py` (the build reads this one)
- `pyproject.toml`
- `native/Sources/MailCTLCapabilityHost/Info.plist`
- `plugins/claude-code/.claude-plugin/plugin.json`

Then run these two commands, with a folder name of your choice for `NAME`:

```bash
python3 scripts/build_distribution.py --output dist/NAME --release --identity 'Developer ID Application: Federico Viticci (4W35M4UN6R)'
scripts/notarize_distribution.sh dist/NAME --asc
```

The first builds and signs the host and `Install MailCTL.app`. `dist/NAME`
must not exist yet. The second sends both apps to Apple for notarization,
staples their tickets, builds and signs the disk image, notarizes and staples
that too, and asks Gatekeeper to accept all three. `--asc` uses the `asc`
command's saved sign-in; you can pass the name of a `notarytool` keychain
profile instead.

The result is `dist/NAME/MailCTL-arm64.dmg` and its `.sha256` file. When this
version has a draft release on GitHub, the script also attaches both files to it
and writes the checksum into its text. It never publishes a release or changes a
published one. Keep the disk image's name: `install.sh` downloads
`releases/latest/download/MailCTL-arm64.dmg`.

### Keep `.build/downloads/runtimes`

This folder decides whether every user is asked for their Mac password on the
next upgrade.

The build prepares Python once (trimmed, compiled, and signed) and keeps it in
`.build/downloads/runtimes`. Later builds reuse it. Users' Macs install Python
under a name made from a hash of those files, and the installer asks for a
password only when that name is new.

Signing the same files twice never gives the same bytes. So if the folder is
deleted, or you build on another Mac, or you spell `--identity` differently
(the name once, the certificate's hash the next time), the build prepares
Python again and its name changes. Every user is then asked for their
password, and gets one more copy of Python in `/Library/MailCTL`.

- The folder is ignored by git. Back it up. `--cache DIR` uses another folder
  in place of `.build/downloads`.
- `scripts/python-runtime.json` records the expected runtime ID under
  `runtimeIDs`, by Mac type and signing identity. Because any process on the
  build Mac can change the cache, a release build fails when the cached
  runtime's ID is not the recorded one. With no ID recorded for this identity,
  it ignores the cache, prepares Python again from the checksummed download,
  and prints the ID: add it to `runtimeIDs` before you notarize.
- If the folder is lost, the last release's app holds the same files in
  `Contents/Resources/Python`. Copy that folder to
  `.build/downloads/runtimes/d51dfd6bb7a6190e`, the name the build uses for
  this identity and the 1.0.0 Python, then build: the recorded ID check
  confirms the copy.
- If a release changes Python on purpose, delete the cached folder, remove
  the recorded ID, build, and record the new ID. Every user is then asked for
  their password.

### Before publishing

The notarization script has already validated the stapled tickets and
Gatekeeper's answer. Also check, on a Mac that has the previous release:

1. Download the disk image, so that macOS quarantines it, and install from it.
2. The installer asked for a password only if this release changes Python.
3. `mailctl doctor` passes and a read works.
4. With remote access set up, a request without the token is refused.

Write down any check you could not run. Do not call a build notarized until
Apple has accepted it and the stapled tickets validate.
