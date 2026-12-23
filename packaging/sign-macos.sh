#!/usr/bin/env bash
# Sign and verify a frozen wattracker.app.
#
# The path is chosen by WATTRACKER_MACOS_SIGNING_IDENTITY:
#
#   unset  ->  local build: auto-pick a stable codesigning identity from the
#              keychain ("Developer ID Application" preferred, then "Apple
#              Development") and sign with it, falling back to ad-hoc only when
#              none exists. Why: macOS Keychain ACLs for ad-hoc code are bound
#              to the binary's cdhash, which changes on every rebuild, so every
#              new build of an ad-hoc app re-prompts for the login password
#              ("Always Allow") when it reads its stored credentials. A
#              certificate-backed signature gives the app a stable designated
#              requirement and the grant sticks. An auto-picked identity that is
#              not Developer ID is never notarized (Apple would reject it).
#              Auto-pick is off under CI (CI is set, even to an empty string)
#              so a runner never signs with whatever personal identity happens
#              to be in its keychain.
#
#   "-" or set but empty
#          ->  force ad-hoc (`codesign -s -`). Empty is ad-hoc, never auto-pick:
#              a caller who wrote WATTRACKER_MACOS_SIGNING_IDENTITY= (or whose
#              CI expanded an unconfigured variable to "") named no identity,
#              and must not be handed whichever personal certificate the
#              keychain happens to hold. Ad-hoc is also what empty meant before
#              auto-pick existed. The bundle gets a valid, verifiable signature
#              bound to nothing. It is enough for the app to run on the machine
#              that built it and to keep the code-signature validation macOS
#              does at exec time happy, but Gatekeeper will still quarantine it
#              after a download, and the Keychain prompts again after every
#              rebuild. Refused whenever any
#              WATTRACKER_MACOS_NOTARY_* credential is set: that is a release,
#              and an ad-hoc signature can never be notarized.
#
#   any other value
#          ->  that identity: hardened runtime, secure timestamp, entitlements,
#              then notarization + stapling when notary credentials are also
#              present. This is the distributable path, and it fails closed:
#              anything set but broken aborts rather than degrading to ad-hoc,
#              in the same spirit as sign-windows.ps1 refusing to emit an
#              unsigned artifact.
#
# Usage: packaging/sign-macos.sh dist/wattracker.app [more paths...]
set -euo pipefail

if [ "$#" -lt 1 ]; then
    echo "usage: $0 <path-to-sign> [more paths...]" >&2
    exit 2
fi

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
entitlements="$here/macos-entitlements.plist"
identity="${WATTRACKER_MACOS_SIGNING_IDENTITY:-}"
# Set when the identity came from the keychain rather than from the caller;
# only then may notarization be skipped for a non-Developer-ID certificate.
auto_picked_name=""

# Print '<sha1> <name>' for the best local codesigning identity, or nothing.
# The SHA-1 is what gets passed to codesign: two certificates with the same
# common name (an expired one left beside its renewal is common) make a
# name-based --sign ambiguous and fail.
pick_local_identity() {
    local listing prefix line
    listing="$(security find-identity -v -p codesigning 2>/dev/null)" || return 0
    for prefix in "Developer ID Application:" "Apple Development:"; do
        while IFS= read -r line; do
            if [[ "$line" =~ ^[[:space:]]*[0-9]+\)[[:space:]]+([0-9A-Fa-f]{40})[[:space:]]+\"(.*)\"$ ]] &&
               [[ "${BASH_REMATCH[2]}" == "$prefix"* ]]; then
                echo "${BASH_REMATCH[1]} ${BASH_REMATCH[2]}"
                return 0
            fi
        done <<<"$listing"
    done
}

# Both tests use +x, not :-, so that set-but-empty counts as set. An empty CI
# variable still counts as CI, and an empty identity is an explicit choice of
# no identity (ad-hoc, below): only a caller with neither variable present at
# all gets a keychain identity picked.
if [ -z "${WATTRACKER_MACOS_SIGNING_IDENTITY+x}" ] && [ -z "${CI+x}" ]; then
    picked="$(pick_local_identity)"
    if [ -n "$picked" ]; then
        identity="${picked%% *}"
        auto_picked_name="${picked#* }"
        echo "Using local signing identity: $auto_picked_name ($identity)"
        echo "      (set WATTRACKER_MACOS_SIGNING_IDENTITY=- to force ad-hoc)"
    fi
fi
if [ "$identity" = "-" ]; then
    identity=""
fi

# Print the name of every non-empty WATTRACKER_MACOS_NOTARY_* variable. The
# list is the prefix, not a hand-kept enumeration: one once omitted
# WATTRACKER_MACOS_NOTARY_KEY_B64, so that credential alone still let an ad-hoc
# build through. ${!prefix@} is plain bash (3.2 included) and expands to
# nothing when no such variable exists, which `set -u` accepts.
notary_vars_set() {
    local name
    for name in ${!WATTRACKER_MACOS_NOTARY_@}; do
        if [ -n "${!name}" ]; then
            echo "$name"
        fi
    done
}

# Notary credentials mean the caller wants a distributable, notarized artifact.
# An ad-hoc signature can never be notarized, so refuse rather than emit one
# under a release step's name: this is what stops `-` (or a missing identity)
# from turning the release path into an ad-hoc build that still "succeeds".
if [ -z "$identity" ] && [ -n "$(notary_vars_set)" ]; then
    echo "refusing to sign ad-hoc while notary credentials are set: an ad-hoc" >&2
    echo "signature cannot be notarized. Set WATTRACKER_MACOS_SIGNING_IDENTITY to a" >&2
    echo "Developer ID identity, or unset the WATTRACKER_MACOS_NOTARY_* variables" >&2
    echo "for a local ad-hoc build." >&2
    exit 1
fi

sign_adhoc() {
    # --deep is deprecated for signing, but a PyInstaller bundle is a tree of
    # dozens of nested dylibs and .so files and there is no manifest of them
    # here; re-signing the lot in one pass is the honest option. The Developer
    # ID path below signs nested code first and the bundle last, which is the
    # order Apple documents.
    codesign --force --deep --sign - --timestamp=none "$1"
    codesign --verify --deep --strict --verbose=2 "$1"
    echo "Ad-hoc signed and verified: $1"
    echo "NOTE: ad-hoc signatures do not pass Gatekeeper on a downloaded copy."
}

sign_developer_id() {
    local target="$1"
    if [ ! -f "$entitlements" ]; then
        echo "missing entitlements file: $entitlements" >&2
        exit 1
    fi
    if [[ "$target" == *.dmg ]]; then
        codesign --force --sign "$identity" --timestamp "$target"
        codesign --verify --verbose=2 "$target"
        echo "Signed ($identity) and verified: $target"
        notarize "$target"
        return
    fi
    # Inside-out: every nested Mach-O first, the bundle itself last. Signing the
    # outer bundle before its contents produces a signature that verifies today
    # and breaks the moment anything nested is touched.
    while IFS= read -r -d '' nested; do
        codesign --force --sign "$identity" --options runtime --timestamp \
            --entitlements "$entitlements" "$nested"
    done < <(find "$target/Contents" -type f \( -name "*.dylib" -o -name "*.so" \) -print0)
    # QtWebEngineProcess.app runs Chromium's JavaScript engine. Sign it
    # before sealing its enclosing QtWebEngineCore.framework.
    while IFS= read -r -d '' nested; do
        if [[ "$nested" == *.app ]]; then
            codesign --force --sign "$identity" --options runtime --timestamp \
                --entitlements "$here/webengine-entitlements.plist" "$nested"
        else
            codesign --force --sign "$identity" --options runtime --timestamp "$nested"
        fi
    done < <(find "$target/Contents" -depth -type d \
        \( -name 'QtWebEngineProcess.app' -o -name '*.framework' \) -print0)
    codesign --force --sign "$identity" --options runtime --timestamp \
        --entitlements "$entitlements" "$target"

    codesign --verify --deep --strict --verbose=2 "$target"
    # A hardened-runtime flag that silently failed to apply is the classic way a
    # notarization submission gets rejected hours later; assert it now.
    # Captured first, never piped into `grep -q`: grep exits at the first
    # match, codesign then dies of SIGPIPE, and under pipefail the pipeline
    # reports failure for a bundle that really does have flags=0x10000(runtime).
    local display
    display="$(codesign --display --verbose=2 "$target" 2>&1)"
    if [[ ! "$display" =~ flags=[^[:space:]]*runtime ]]; then
        echo "hardened runtime was not applied to $target" >&2
        exit 1
    fi
    echo "Signed ($identity) and verified: $target"
    notarize "$target"
}

# Notary credentials deliberately have no "--apple-id/--team-id/--password"
# form. argv is world-readable to every process on the machine (`ps -ww`), so an
# app-specific password passed that way is disclosed to any other local process
# for the lifetime of the submission - which for `--wait` is minutes. That is
# exactly the bar docs/windows-security.md holds sign-windows.ps1 to when it
# refuses to put the PFX password on a child process command line. Both accepted
# forms keep the secret out of argv: a keychain profile keeps it in the keychain,
# and an App Store Connect API key keeps it in a file whose path is not secret.
notarize() {
    local target="$1"
    local -a creds=()
    if [ -n "$auto_picked_name" ] && [[ "$auto_picked_name" != "Developer ID Application:"* ]]; then
        echo "NOTE: $target is signed with a local development identity and is not notarized;" >&2
        echo "      it runs on this Mac only." >&2
        return 0
    fi
    if [ -n "${WATTRACKER_MACOS_NOTARY_PROFILE:-}" ]; then
        # Created out of band by `xcrun notarytool store-credentials`, which
        # prompts for the password on a tty. Preferred for local releases.
        creds=(--keychain-profile "$WATTRACKER_MACOS_NOTARY_PROFILE")
    elif [ -n "${WATTRACKER_MACOS_NOTARY_KEY_PATH:-}" ] &&
         [ -n "${WATTRACKER_MACOS_NOTARY_KEY_ID:-}" ] &&
         [ -n "${WATTRACKER_MACOS_NOTARY_ISSUER:-}" ]; then
        # App Store Connect API key. The only secret is the .p8 file itself;
        # the key id and issuer uuid are identifiers, not credentials. This is
        # the form CI uses, because a keychain profile cannot be provisioned
        # non-interactively.
        if [ ! -f "$WATTRACKER_MACOS_NOTARY_KEY_PATH" ]; then
            echo "notary key file not found: $WATTRACKER_MACOS_NOTARY_KEY_PATH" >&2
            exit 1
        fi
        creds=(--key "$WATTRACKER_MACOS_NOTARY_KEY_PATH"
               --key-id "$WATTRACKER_MACOS_NOTARY_KEY_ID"
               --issuer "$WATTRACKER_MACOS_NOTARY_ISSUER")
    elif [ -n "$(notary_vars_set)" ]; then
        # Some notary variable is set but neither complete form is: the caller
        # asked for notarization and would silently get none. Fail closed.
        echo "incomplete notary credentials (set: $(notary_vars_set | tr '\n' ' ')):" >&2
        echo "set WATTRACKER_MACOS_NOTARY_PROFILE, or all of WATTRACKER_MACOS_NOTARY_KEY_PATH," >&2
        echo "WATTRACKER_MACOS_NOTARY_KEY_ID and WATTRACKER_MACOS_NOTARY_ISSUER." >&2
        exit 1
    else
        echo "NOTE: no notary credentials set; $target is signed but NOT notarized." >&2
        echo "      Gatekeeper will still refuse it on another Mac." >&2
        return 0
    fi
    if [[ "$target" == *.dmg ]]; then
        xcrun notarytool submit "$target" "${creds[@]}" --wait
        xcrun stapler staple "$target"
        xcrun stapler validate "$target"
        # A disk image is assessed by its own signature: without
        # --context context:primary-signature spctl rejects every DMG,
        # notarized or not, with "Insufficient Context".
        spctl --assess --type open --context context:primary-signature --verbose=2 "$target"
        echo "Notarized and stapled: $target"
        return
    fi
    # notarytool only accepts a zip, dmg or pkg - never a bare .app directory.
    # ditto -c -k --keepParent is the archiver Apple documents for this; plain
    # `zip` mangles the symlinked framework layout and invalidates the
    # signature before the service ever sees it.
    local archive
    archive="$(mktemp -d)/$(basename "$target").zip"
    ditto -c -k --keepParent "$target" "$archive"
    xcrun notarytool submit "$archive" "${creds[@]}" --wait
    # Stapling the .app (not the zip) so the ticket travels inside the bundle
    # and the DMG built afterwards carries it.
    xcrun stapler staple "$target"
    xcrun stapler validate "$target"
    spctl --assess --type execute --verbose=2 "$target"
    rm -rf "$(dirname "$archive")"
    echo "Notarized and stapled: $target"
}

for target in "$@"; do
    if [ ! -e "$target" ]; then
        echo "no such path: $target" >&2
        exit 1
    fi
    if [ -n "$identity" ]; then
        sign_developer_id "$target"
    else
        sign_adhoc "$target"
    fi
done
