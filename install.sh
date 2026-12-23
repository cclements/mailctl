#!/bin/bash
# Verify the complete app before running its bundled installer.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd -P)"
ORIGINAL_ARGS=("$@")
APP=""
FROM_SOURCE=0
ALLOW_LOCAL=0
BUILD_OUTPUT=""
OPTIONS=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --prebuilt) APP="${2:?Missing app path}"; shift 2 ;;
        --from-source) FROM_SOURCE=1; shift ;;
        --allow-local-build) ALLOW_LOCAL=1; shift ;;
        --build-output) BUILD_OUTPUT="${2:?Missing output directory}"; shift 2 ;;
        --bootstrap|--add-to-path|--dry-run|--migrate-signing|--adopt-existing-install) OPTIONS+=("$1"); shift ;;
        -h|--help)
            cat <<'EOF'
Usage: ./install.sh [options]

Default: download and install the notarized MailCTL release.
  --from-source             Build with a persistent local signing certificate
  --prebuilt APP            Install an app you already downloaded or built
  --allow-local-build       Accept a certificate-signed local build
  --build-output DIRECTORY  Choose a new source-build directory
  --bootstrap               Run guided setup after installing
  --add-to-path             Add the commands folder to your shell's PATH
  --dry-run                 Verify and show the plan without installing
  --migrate-signing         Allow a certificate change; permissions may reset
  --adopt-existing-install  Replace a reviewed installation without a manifest

MAILCTL_PREFIX changes the install root (default: HOME). MAILCTL_BIN_DIR,
MAILCTL_APP_DIR, MAILCTL_SUPPORT_DIR and MAILCTL_LAUNCH_AGENT_DIR override
individual locations. MAILCTL_CODESIGN_IDENTITY selects a build certificate.
EOF
            exit 0 ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
done
# A local build skips the Developer ID and Gatekeeper checks, so it is only
# for an app named here or built from this checkout, never the download.
if [[ "$ALLOW_LOCAL" == 1 && -z "$APP" && "$FROM_SOURCE" == 0 ]]; then
    echo "--allow-local-build needs --prebuilt APP or --from-source." >&2; exit 2
fi
[[ "$(uname -s)" == Darwin ]] || { echo "MailCTL requires macOS." >&2; exit 1; }
if [[ "$FROM_SOURCE" == 1 ]]; then
    [[ -z "$APP" ]] || { echo "Choose --from-source or --prebuilt." >&2; exit 2; }
    BUILD_OUTPUT="${BUILD_OUTPUT:-$ROOT/.build/source-$(date +%Y%m%d-%H%M%S)-$$}"
    BUILD_ARGS=(--output "$BUILD_OUTPUT")
    if [[ -n "${MAILCTL_CODESIGN_IDENTITY:-}" ]]; then BUILD_ARGS+=(--identity "$MAILCTL_CODESIGN_IDENTITY"); fi
    if [[ -n "${MAILCTL_SIGNING_DIRECTORY:-}" ]]; then BUILD_ARGS+=(--signing-directory "$MAILCTL_SIGNING_DIRECTORY"); fi
    python3 "$ROOT/scripts/build_distribution.py" "${BUILD_ARGS[@]}"
    APP="$BUILD_OUTPUT/MailCTL Capability Host.app"
    ALLOW_LOCAL=1
fi
if [[ -z "$APP" ]]; then
    exec /bin/bash "$ROOT/scripts/download_release.sh" ${ORIGINAL_ARGS[@]+"${ORIGINAL_ARGS[@]}"}
fi
APP="$(cd "$APP" && pwd -P)"
REQUIREMENT='=identifier "net.macstories.mailctl.capability-host-2"'
/usr/bin/codesign --verify --deep --strict -R "$REQUIREMENT" "$APP"
if [[ "$ALLOW_LOCAL" == 1 ]]; then
    SIGNATURE="$(/usr/bin/codesign -dvvv "$APP" 2>&1)"
    [[ "$SIGNATURE" == *"Authority="* && "$SIGNATURE" != *"Signature=adhoc"* ]] || { echo "A local build needs a persistent certificate." >&2; exit 1; }
    # The installer then pins this exact build, not the Developer ID.
    OPTIONS+=(--allow-local-build)
else
    /usr/bin/codesign --verify --strict -R "$REQUIREMENT and anchor apple generic and certificate leaf[field.1.2.840.113635.100.6.1.13] exists and certificate leaf[subject.OU] = \"4W35M4UN6R\"" "$APP"
    /usr/sbin/spctl --assess --type execute "$APP"
fi
PYTHON="$APP/Contents/Resources/Python/bin/python3.13"
# Bash 3.2 treats an empty array as unset under set -u.
exec "$PYTHON" -I -S -B "$APP/Contents/Resources/Distribution/install_distribution.py" --app "$APP" ${OPTIONS[@]+"${OPTIONS[@]}"}
