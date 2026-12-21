#!/bin/bash
# Remove only files that still match MailCTL's installation record.
set -euo pipefail
INSTALL_ROOT="${MAILCTL_PREFIX:-$HOME}"
APP="${MAILCTL_APP_DIR:-$INSTALL_ROOT/Applications}/MailCTL Capability Host.app"
if [[ "${1:-}" == --help || "${1:-}" == -h ]]; then
    echo 'Usage: ./uninstall.sh [--dry-run]'
    echo 'Removes the recorded app, commands, and host service. Keeps settings, templates,'
    echo 'the protected Python under /Library/MailCTL, and your mail.'
    exit 0
fi
/usr/bin/codesign --verify --deep --strict -R '=identifier "net.macstories.mailctl.capability-host-2" or identifier "net.macstories.mailctl.capability-host"' "$APP"
PYTHON="$(cat "$APP/Contents/Resources/mailctl-capability-python-path")"
exec "$PYTHON" -I -S -B "$APP/Contents/Resources/Distribution/install_distribution.py" --app "$APP" --uninstall "$@"
