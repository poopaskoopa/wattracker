#!/usr/bin/env bash
# Release-only front end to sign-macos.sh. Every signing step of
# .github/workflows/macos-release.yml calls this - the bundle and the DMG alike -
# so the two cannot drift apart again. They did once: only the bundle step was
# given the identity and the notary key, so the DMG step signed ad hoc, skipped
# notarization, and the result still uploaded as wattracker-macos-signed (#532).
#
# It requires the Developer ID identity and the App Store Connect API key,
# writes the key to a private file for the life of this one call, runs
# sign-macos.sh, and then checks the result itself: each target must carry a
# Developer ID signature (not ad hoc) and a stapled notarization ticket. A
# release that is not both fails here instead of uploading.
#
# Not for local builds: packaging/build-macos.sh calls sign-macos.sh directly.
#
# Usage: packaging/sign-macos-release.sh <path-to-sign> [more paths...]
set -euo pipefail

if [ "$#" -lt 1 ]; then
    echo "usage: $0 <path-to-sign> [more paths...]" >&2
    exit 2
fi

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ -z "${WATTRACKER_MACOS_SIGNING_IDENTITY:-}" ]; then
    echo "Protected signing identity is required" >&2
    exit 1
fi
# "-" means ad-hoc to sign-macos.sh; it would ship an un-notarized build under
# the signed artifact's name.
if [ "$WATTRACKER_MACOS_SIGNING_IDENTITY" = "-" ]; then
    echo "WATTRACKER_MACOS_SIGNING_IDENTITY is '-' (ad-hoc); a signed release needs a Developer ID identity" >&2
    exit 1
fi
if [ -z "${WATTRACKER_MACOS_NOTARY_KEY_B64:-}" ] ||
   [ -z "${WATTRACKER_MACOS_NOTARY_KEY_ID:-}" ] ||
   [ -z "${WATTRACKER_MACOS_NOTARY_ISSUER:-}" ]; then
    echo "Notary API key, key id and issuer are all required; an un-notarized release is not shippable" >&2
    exit 1
fi
if [ -z "${RUNNER_TEMP:-}" ] || [ ! -d "$RUNNER_TEMP" ]; then
    echo "RUNNER_TEMP must name an existing directory" >&2
    exit 1
fi

# A fresh 0700 directory per call, so the bundle step and the DMG step each
# write and remove their own copy of the key and neither depends on the other
# having left one behind.
key_dir="$(mktemp -d "$RUNNER_TEMP/notary.XXXXXX")"
trap 'rm -rf "$key_dir"' EXIT
key="$key_dir/notary.p8"
(umask 077; printf '%s' "$WATTRACKER_MACOS_NOTARY_KEY_B64" | base64 --decode > "$key")
if [ ! -s "$key" ]; then
    echo "WATTRACKER_MACOS_NOTARY_KEY_B64 decoded to an empty key" >&2
    exit 1
fi
export WATTRACKER_MACOS_NOTARY_KEY_PATH="$key"
# The decoded file is all sign-macos.sh needs; keep the encoded secret out of
# its environment and every process it starts.
unset WATTRACKER_MACOS_NOTARY_KEY_B64

"$here/sign-macos.sh" "$@"

# sign-macos.sh fails closed on its own, but this is the last thing between its
# output and the upload, so assert the outcome rather than trust the path taken.
# Captured, never piped into grep -q (see sign-macos.sh for the SIGPIPE trap).
for target in "$@"; do
    if ! display="$(codesign --display --verbose=2 "$target" 2>&1)"; then
        echo "$target is not signed: $display" >&2
        exit 1
    fi
    if [[ "$display" == *"Signature=adhoc"* ]]; then
        echo "$target is signed ad hoc; a release must carry a Developer ID signature" >&2
        exit 1
    fi
    if [[ "$display" != *"Authority=Developer ID Application:"* ]]; then
        echo "$target is not signed by a Developer ID Application identity" >&2
        exit 1
    fi
    if ! xcrun stapler validate "$target"; then
        echo "$target has no valid stapled notarization ticket" >&2
        exit 1
    fi
    echo "Release check passed (Developer ID, notarized, stapled): $target"
done
