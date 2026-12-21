#!/bin/bash
# Download the default release; the installer verifies publisher and Gatekeeper.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ARCH="$(uname -m)"
case "$ARCH" in arm64|x86_64) ;; *) echo "Unsupported Mac architecture: $ARCH" >&2; exit 1 ;; esac
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/mailctl-download.XXXXXX")"
MOUNT="$STAGE/mounted"
mkdir "$MOUNT"
cleanup() {
    /usr/bin/hdiutil detach "$MOUNT" -quiet >/dev/null 2>&1 || true
    /usr/bin/trash "$STAGE" >/dev/null 2>&1 || true
}
trap 'download_status=$?; cleanup; exit "$download_status"' EXIT
# With a trap, bash waits for the installer before it cleans up. The installer
# runs from the mounted image, and rolls back from there when the window closes.
trap 'exit 1' HUP TERM
URL="https://github.com/viticci/mailctl/releases/latest/download/MailCTL-$ARCH.dmg"
echo "Downloading the signed MailCTL release for ${ARCH}..."
if ! /usr/bin/curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' --tlsv1.2 "$URL" -o "$STAGE/MailCTL.dmg"; then
    echo "No downloadable release was available. To build this checkout for free, run ./install.sh --from-source." >&2
    exit 1
fi
# The release image is signed with the same Developer ID as its app
# (scripts/notarize_distribution.sh). Check that before macOS reads the image.
PUBLISHER='anchor apple generic and certificate leaf[field.1.2.840.113635.100.6.1.13] exists and certificate leaf[subject.OU] = "4W35M4UN6R"'
if ! /usr/bin/codesign --verify --strict -R "=$PUBLISHER" "$STAGE/MailCTL.dmg"; then
    echo "The downloaded disk image is not signed by MailCTL's publisher. Nothing was installed." >&2
    exit 1
fi
/usr/bin/hdiutil attach "$STAGE/MailCTL.dmg" -readonly -nobrowse -mountpoint "$MOUNT" -quiet
/bin/bash "$ROOT/install.sh" --prebuilt "$MOUNT/MailCTL Capability Host.app" "$@"
