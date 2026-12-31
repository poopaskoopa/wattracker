# macOS packaging

wattracker ships on macOS as `wattracker.app` inside a DMG. The whole pipeline
is one command:

```sh
packaging/build-macos.sh
```

That creates a throwaway build venv under `build/`, runs the test suite, freezes
the app, signs it, smoke-tests the signed bundle, and writes
`release/wattracker-macos-<arch>.dmg` plus a `.sha256`. Set
`WATTRACKER_BUILD_PYTHON` if `python3` on PATH is older than 3.12 (macOS
frequently has a 3.8 in `/Library/Frameworks` ahead of everything else).

## What gets built

`packaging/wattracker.spec` is one spec shared by Windows and macOS. The
Analysis - entry point, the `web/templates` and `web/static` trees, the uvicorn
and keyring hidden imports - is deliberately common, because a missing data tree
or hidden import is the failure mode that packaging actually has, and two specs
would drift. Only the genuinely per-OS parts branch:

| | Windows | macOS |
|---|---|---|
| bleak backend collected | `bleak.backends.winrt` | `bleak.backends.corebluetooth` |
| output | `dist/wattracker/wattracker.exe` | `dist/wattracker.app` (plus the same onedir) |

PyInstaller is pinned in the `package` extra of `pyproject.toml`
(`pyinstaller==6.16.0`) so the Windows and macOS release builds cannot drift.

### Info.plist choices

- `CFBundleIdentifier` is `com.wattracker.wattracker`.
- `CFBundleShortVersionString` preserves the semantic `X.Y.Z` release, while
  `CFBundleVersion` is `major.minor.build-id`. The build ID counts reachable
  commits plus reachable valid desktop tags. Signed stable `vX.Y.Z` tags must
  be annotated, so they take precedence over lightweight preview tags on the
  same commit and advance the sequence before the next commit; this keeps
  previews ordered before the release. The sequence also ignores iOS tags. It
  assumes counted tags remain: deleting a
  previously counted desktop tag can make a later build reuse an earlier
  native build ID. A stable hotfix tag cut from an older commit can also have a
  lower build ID than a newer preview with the same major and minor version.
  It is a numeric sequence rather than the PEP 440 string
  because Apple's field accepts numeric components only. The shared 32-bit
  build ID is capped at 4,294,967,295 to fit Windows version resources; major
  and minor are each capped at 65,535 for Windows compatibility. Native app
  builds fail in a shallow checkout because its partial history cannot
  produce a comparable sequence; the wheel version itself still matches
  setuptools-scm's shallow-checkout result. CI fetches full history.
- The bundle uses a windowed executable and a regular Dock icon. Qt WebEngine
  displays the existing local UI inside the application window.
- `NSBluetoothAlwaysUsageDescription` is set. Without a purpose string macOS
  terminates the process the instant CoreBluetooth is touched, so the ride page
  would kill the app rather than prompt.

### Quitting

Close the window or press Command-Q. Both shut down the embedded server.
Minimizing the window keeps the server and sync running.

## Signing

`packaging/sign-macos.sh <path>` accepts the frozen `wattracker.app` or the
generated DMG. Its signing path is selected by
`WATTRACKER_MACOS_SIGNING_IDENTITY`:

**Unset, local build: a stable local identity.** The script looks in the
keychain (`security find-identity -v -p codesigning`) for a "Developer ID
Application" identity, then an "Apple Development" one, and signs with it by
SHA-1 through the identity path below. This exists because Keychain access
grants for ad-hoc code are bound to its cdhash, which changes with every build:
an ad-hoc app asks for the login password and "Always Allow" again after every
rebuild. A certificate-backed signature keeps a stable designated requirement,
so one "Always Allow" survives rebuilds. An auto-picked identity that is not
Developer ID is never notarized. With no identity in the keychain it falls back
to ad-hoc. Auto-pick is skipped whenever `CI` is set (even to an empty
string), so a runner never signs with an identity that happens to be in its
keychain. It runs only when the variable is truly unset: set but empty
(`WATTRACKER_MACOS_SIGNING_IDENTITY=`, or a CI expression over an unconfigured
variable) names no identity, so it means ad-hoc, exactly as `-` does, and never
picks up a personal certificate from the keychain.

**Ad-hoc (`WATTRACKER_MACOS_SIGNING_IDENTITY=-` or set but empty, CI, or no
local identity).**
`codesign -s -` gives the app bundle (and, when the build script signs the
finished image, the DMG) a valid signature bound to no identity. It is enough
for macOS's exec-time signature validation and for running the app on the
machine that built it. It does **not** satisfy Gatekeeper: a user who downloads
the DMG gets "wattracker is damaged and can't be opened" or a quarantine block,
and has to clear the quarantine attribute by hand
(`xattr -d com.apple.quarantine`). Ad-hoc is a build-integrity measure, not a
distribution measure. For that reason the script refuses to sign ad-hoc while
any `WATTRACKER_MACOS_NOTARY_*` credential is set (that is a release, and an
ad-hoc signature cannot be notarized), and the signed release workflow rejects
`-` as its identity outright.

**Developer ID.** Set `WATTRACKER_MACOS_SIGNING_IDENTITY` to the identity name
or SHA-1.
For the app, the script signs inside-out (every nested `.dylib`/`.so` first,
the bundle last) with `--options runtime --timestamp` and
`packaging/macos-entitlements.plist`, verifies with
`codesign --verify --deep --strict`, and asserts the hardened-runtime flag
actually landed. For the DMG, it signs the disk image directly with a secure
timestamp, verifies it, and then runs the same notarization/stapling flow. It
fails closed: an identity that is set but broken aborts rather than quietly
degrading to ad-hoc, matching `sign-windows.ps1`'s refusal to emit an unsigned
artifact.

The entitlements are the minimum a frozen CPython is known to need -
`allow-unsigned-executable-memory` for ctypes/libffi trampolines and
`disable-library-validation` because keyring's Keychain backend and bleak reach
system frameworks through ctypes/pyobjc.

### Notarization

Once an identity is set, the script notarizes when notary credentials are
present, and prints a loud warning when none are. A partial set (any
`WATTRACKER_MACOS_NOTARY_*` variable non-empty, but neither complete form below)
is an error, not a warning: the caller asked for notarization and would
otherwise silently get none.

- `WATTRACKER_MACOS_NOTARY_PROFILE` - a profile created out of band by
  `xcrun notarytool store-credentials`, which prompts for the password on a tty.
  Preferred for local releases; the secret stays in the keychain.
- `WATTRACKER_MACOS_NOTARY_KEY_PATH` + `WATTRACKER_MACOS_NOTARY_KEY_ID` +
  `WATTRACKER_MACOS_NOTARY_ISSUER` - an App Store Connect API key. The only
  secret is the `.p8` file; the key id and issuer are identifiers. This is what
  CI uses, because a keychain profile cannot be provisioned non-interactively.

There is deliberately **no** `--apple-id/--team-id/--password` form. `notarytool`
accepts an app-specific password only on its argv, and argv is readable by every
process on the machine (`ps -ww`) for the entire lifetime of a `--wait`
submission. `docs/windows-security.md` holds `sign-windows.ps1` to exactly this
bar when it refuses to put the PFX password on a child process command line, so
the macOS script is held to it too.

For the app, it archives the bundle with `ditto -c -k --keepParent` (notarytool
refuses a bare `.app`, and plain `zip` mangles the symlinked framework layout
and invalidates the signature before Apple ever sees it), runs
`xcrun notarytool submit --wait`, then staples the ticket into the `.app` so
the DMG built afterwards carries it. For the finished DMG, it submits the disk
image directly, staples its ticket, and finally asserts with `stapler validate`
and `spctl --assess --type open --context context:primary-signature` (without
that context `spctl` rejects every disk image as "Insufficient Context").

## First run

A freshly installed app has no account, so the first thing a new user sees is
the setup wizard at `/welcome`: it creates the account, signs them in with the
same request, and continues into the existing weight/folder/FTP/ZwiftPower
steps. Once an account exists nothing intercepts - `/login` signs in and
`/register` is governed by `WATTRACKER_ALLOW_REGISTRATION` as before.

**Everything the first run needs is in the desktop window.** That is a packaging
constraint, not a UI preference: a Finder-launched `.app` has no terminal, and
macOS discards its stdout. Nothing printed to the console on first start can be
assumed to have been read - not an instruction, not a warning, not a value the
user is expected to copy. Anything a first-time user must act on has to reach
them through a page they can already see.

## Smoke test

`packaging/smoke_frozen_macos.py` is the macOS counterpart of
`smoke_frozen.ps1`, and shares its HTTP assertions with the installed-wheel
smoke test through `packaging/smoke_http.py`.

It launches the frozen app **twice**:

1. `Contents/MacOS/wattracker` as a plain child process, which gives a real pid
   and captured stdout/stderr;
2. `open` on the bundle, which goes through LaunchServices exactly as a
   double-click in Finder does - no tty, no inherited shell environment, the
   `Info.plist` actually consulted. This is the path the `BUNDLE` step exists
   for, so it is the one worth proving. Environment isolation still works here
   because `open --env` is available on current macOS.

Each run then asserts more than a 200: the login page's rendered markup, real
CSS from `/static/style.css`, both vendored chart bundles, the register form,
and - the macOS-specific check - that `/settings` reports the **system
keychain** backend. keyring resolves its backend by runtime discovery, so a
`keyring.backends.macOS` that failed to package degrades silently to the
file-key fallback; no HTTP status code would reveal that, but the settings page
does. It also reports whether the ride page sees Bluetooth, which is how a
missing CoreBluetooth backend shows up.

**Data safety.** Every run gets a fresh temporary directory and overrides `HOME`
as well as `WATTRACKER_DATA_DIR`, `WATTRACKER_DB` and
`WATTRACKER_ACTIVITIES_DIR`; all inherited `WATTRACKER_*` variables are stripped
from the child environment first. The port is kernel-assigned, never the default
8000, so a wattracker already running on the machine is never disturbed. As a
backstop the real `~/.wattracker/wattracker.db` size and mtime are captured
before the run and compared after; a mismatch fails the smoke test.

## Automatic local updates

`scripts/macos_auto_update.py` keeps a locally built, certificate-signed
`Wattracker.app` up to date with `main`, so that a merged desktop change needs
no manual rebuild. It is opt-in, per user, and for Apple silicon. It builds
locally rather than installing the rolling preview because the preview is
ad-hoc signed, which breaks the app's Keychain grants on every update.

```sh
# Once, from an up-to-date checkout of main. <sha> is the commit of main that
# the app in /Applications was built from.
/usr/bin/python3 scripts/macos_auto_update.py install --installed-commit <sha>

/usr/bin/python3 scripts/macos_auto_update.py status
/usr/bin/python3 scripts/macos_auto_update.py run-now     # check now; also retries a commit it gave up on
/usr/bin/python3 scripts/macos_auto_update.py uninstall   # keeps the app and the database backups
```

`install` takes `--app` (default: the bundle in `/Applications`, under either
capitalisation) and `--build-python` (default: uv's
`cpython-3.12-macos-aarch64-none`; anything that is not native arm64 Python
3.12+ is refused). Run it again to change either, or after replacing the app by
hand, with the new `--installed-commit`.

### What a run does

A LaunchAgent (`com.wattracker.auto-update`) runs at login and every 30
minutes. Each run:

1. Fetches `main`, and nothing else, into its own clone. `main` must still
   contain the installed commit.
2. Stops if nothing under `wattracker/`, `packaging/` or `pyproject.toml`
   changed since the installed commit. The cloud modules that the desktop app
   cannot import are left out; a test recomputes the import graph.
3. Asks GitHub's public API, without credentials, for the checks of that exact
   commit. `tests` and `package-unsigned` must have succeeded, every other build
   or test job must have finished without failing, and cancelled jobs are
   fine. Deploy and monitoring jobs (`IGNORED_CHECKS`) are not considered.
4. Waits if Wattracker is open, under whatever bundle name, or a server is
   running from a checkout. It never quits either. Opening Wattracker during a
   build stops the build within a few seconds. A build that finished but had to
   wait is kept, checked again and used once Wattracker is closed.
5. Runs `packaging/build-macos.sh` with a fixed environment and without the
   test suite and the DMG. Signing and the smoke test stay; the smoke test
   shows a second Wattracker icon in the Dock for a moment.
6. Requires a valid signature, the same bundle ID and Team ID as the installed
   app, arm64, and that the new app meets the installed app's designated
   requirement, which is what the Keychain grant is bound to.
7. If `SCHEMA_VERSION` differs, copies the live database to
   `~/.wattracker/backups/auto-update-*.db` and checks the copy. It keeps its
   own latest two and touches no other backup. A database newer than the commit,
   or a commit whose `SCHEMA_VERSION` is not a plain number, stops the update.
8. Takes the app's own `desktop.lock`, checks again that nothing is running and
   that the database has not changed, and exchanges the two bundles in one
   atomic step. If the installed result does not verify, it exchanges them back.
   The new bundle is flushed to disk and the exchange recorded in `swap.json`
   first, so after a power loss the next run finishes or undoes it, and the old
   app always ends up in `previous/`.

A failed build is tried three times per commit, at least one and then two hours
apart. An update and a commit that cannot be installed each give one
notification, and so does a standstill of three days, whatever its cause. If
`state.json` or `config.json` is damaged, updates stop, a notification says so
at most every three days, and `status` shows it. `install --installed-commit
<sha>` repairs both.

The updater does not update itself, because a broken copy could not repair
itself. When `main` has a different version it says so once and `status` shows
it; run `install` again from an up-to-date checkout. App updates go on meanwhile.

Everything it owns is in `~/Library/Application Support/wattracker-updater/`:
the clone, `state.json`, `updater.log`, `build.log` and `previous/`, which holds
the one previous app. To go back to it, `uninstall` would delete it, so first
quit Wattracker and copy it out:

```sh
ditto ~/Library/Application\ Support/wattracker-updater/previous/Wattracker.app.previous ~/Desktop/Wattracker.app
```

Then uninstall the updater, or it will install the newer commit again on the
next desktop change, and replace the app in `/Applications` with the copy. If the
newer version migrated the database, restore the matching backup as well: an
older app refuses a newer database.

### Trust

Whatever reaches `main` with green checks runs on this Mac as this user, and so
does whatever pip resolves for it: the dependencies are not hash-locked. That is
what a manual build trusts too, but nobody looks first. `scripts/`, `packaging/`
and `pyproject.toml` need owner review through `.github/CODEOWNERS`;
`wattracker/` does not.

- The agent runs a copy in the folder above (mode 0700), never a file in a
  checkout, under `/usr/bin/python3 -I`, so a branch being worked on cannot
  change it. Only `install` replaces that copy.
- The repository URL and numeric ID are constants in the file. The user's git and
  pip configuration, credential helpers and hooks are not used, redirects are
  refused, and no request carries a credential or anything about the user.

### If macOS refuses the exchange

macOS can stop a background program from changing another app. The updater then
says so, leaves the installed app alone and does not rebuild that commit. Allow
`python3` under System Settings > Privacy & Security > App Management, then use
`run-now`. That permission covers every script the system Python runs in the
background, so give it only if it is needed.

## CI

`.github/workflows/macos-release.yml` runs on a `v*` tag push only, and is
enabled. No desktop signing secret exists yet, so a tag pushed today would stop
at the certificate import. It is three jobs, so that the code that builds the
app is never on the same machine as the signing key (#575):

| Job | Environment | Does |
|---|---|---|
| `build` | none, no secrets | tag, ancestry and version checks, dependency install, full test suite, wheel smoke, frozen build, smoke of the unsigned bundle |
| `sign` | `macos-code-signing` | ancestry check, certificate import, sign and notarize the bundle, DMG, sign and notarize the DMG, checksum |
| `verify` | none, no secrets | smoke the app taken out of the signed DMG, then publish the DMG as `wattracker-macos-signed` |

`sign` installs nothing and never launches the app. The bundle reaches it as a
tar archive, because `upload-artifact` drops executable bits and the symlinks a
framework needs; the `build` smoke test runs a copy unpacked from that same
archive. Artifacts named `internal-*` are hand-offs between jobs, not releases:
the unsigned bundle, and the signed DMG before it has been smoke-tested. They
expire after 7 days, so an approval that takes longer needs a fresh run.

`build` and `sign` both refuse a tag whose commit is not an ancestor of
`refs/remotes/origin/main` (in full: a tag named `origin/main` would shadow the
short name), in `sign` before any step that names a secret. That check lives
in the tagged commit's own copy of the workflow, so it stops a mistake rather
than somebody tagging an altered workflow. The controls for that are repository
settings, created 2026-12-25:

- Environment `macos-code-signing` (and `windows-code-signing`, for the
  disabled Windows workflow): the owner is the required reviewer, self-review is
  allowed, administrators cannot bypass the protection rules, and the only
  deployment policy is the tag pattern `v*`. No branch can deploy to either.
- Tag ruleset "Desktop release tag policy" (id 30497980), active on
  `refs/tags/v*`: only the repository Admin role can create, move or delete
  such a tag.

`packaging/` and `pyproject.toml` need owner review through
`.github/CODEOWNERS`. The preview publisher is unaffected: its tags are
`preview-*`.

Do not move the `sign` job to a self-hosted runner: it imports a Developer ID
key into a keychain it creates and deletes, and on a developer's own machine
that would happen next to the login keychain the script is written never to
touch.

The Developer ID key is imported in the workflow rather than in
`sign-macos.sh`, into a dedicated keychain created and deleted on the runner.
Locally the identity already lives in the developer's login keychain and the
script must not touch it. The `.p12` is written with a 077 umask and removed by
a trap however the import ends, and the keychain's path is exported before the
keychain is created, so the cleanup step deletes it after a failed import too.
Configure, on the `macos-code-signing` environment and not on the repository:

- secrets `WATTRACKER_MACOS_SIGNING_P12_B64` and
  `WATTRACKER_MACOS_SIGNING_P12_PASSWORD`;
- variable `WATTRACKER_MACOS_SIGNING_IDENTITY`;
- secrets `WATTRACKER_MACOS_NOTARY_KEY_B64` (base64 of the App Store Connect
  `.p8`), `WATTRACKER_MACOS_NOTARY_KEY_ID`, `WATTRACKER_MACOS_NOTARY_ISSUER`.

Both signing steps - the bundle, and the DMG - call
`packaging/sign-macos-release.sh` with the same identity and notary
environment, and each runs that script and nothing else. Staging the DMG
(`ditto`, `hdiutil`) and checksumming it are separate steps before and after
the DMG signing step, so neither sees the identity or the notary key.

`sign-macos-release.sh` refuses a missing or `-` identity and a missing key,
key id or issuer; writes the `.p8` into a fresh 0700 directory under
`$RUNNER_TEMP` that it removes on exit; unsets the base64 secret before running
`sign-macos.sh`; and afterwards asserts that each target has a Developer ID
Application signature (not `Signature=adhoc`) and passes `stapler validate`.
Before the #532 fix the DMG step had none of that environment, so the image was signed ad hoc, never
notarized, and still uploaded as `wattracker-macos-signed`; the end-of-step
check fails the signing step on any such regression, so the checksum and
upload steps never run.

Within the `sign` job, secrets are scoped to the steps that need them: checkout,
the hand-off, DMG staging, the checksum and upload never see them. Dependency
installation, tests, the frozen build and the smoke tests are in other jobs.

**Residual, and it is not fixable in shell:** `security import` accepts the p12
passphrase only through `-P` - its only alternative is an interactive GUI
prompt, which a headless runner cannot answer - so that single argv exposure
remains. It is one short-lived `security` invocation on a single-tenant
ephemeral VM. The real fix is hosted signing with a non-exportable key (the
macOS analogue of the Azure Trusted Signing path `windows-security.md`
recommends), not a shell workaround. Notarization, which had the same problem
and *was* fixable, has been moved off argv entirely.

## Known gaps

- **Nothing beyond ad-hoc signing has been executed.** There is no Developer ID
  certificate and no Apple Developer account attached to this repository, so the
  hardened-runtime signing, the entitlements file, the notarization submission,
  the stapling, and the CI keychain import are all written but unrun. Treat the
  first real Developer ID build as a debugging session, not a release.
- **Ad-hoc artifacts are not distributable.** A downloaded DMG will be
  quarantined. Do not describe an ad-hoc build as signed in any user-facing
  sense.
- **arm64 only.** The build produces a single-architecture app for the machine
  it runs on; there is no universal2 binary, so an Intel Mac needs its own
  build. Making it universal means universal2 wheels for numpy/scipy/pandas and
  a `target_arch="universal2"` EXE, which has not been attempted.
- The bundle currently uses the default macOS icon.
- **Bluetooth permission is unverified.** The purpose string is set, but the TCC
  prompt and an actual trainer connection from inside the `.app` have not been
  exercised - the smoke test only proves bleak and its CoreBluetooth backend
  import.
- The HTTP smoke uses headless mode. Separately check a Finder launch, the
  setup page, file import, downloads, closing the window and reopening it.
- **The `open --env` isolation is macOS-version dependent.** It works on current
  macOS; on an older release without that flag the LaunchServices half of the
  smoke test would run against the real `HOME`, which is why it must never be
  weakened into a non-isolated fallback.
- **The three-job release has never run on a real tag.** The hand-off, the
  ancestry check and the certificate import's cleanup are exercised by
  `tests/test_desktop_signing_boundary.py` with fake tools; the environment
  approval, the artifact transfer and everything Apple's side does are not.
- Python dependencies in the `build` job are not hash-locked.
- **The automatic updater has not replaced an app in `/Applications` yet.** Its
  tests use temporary folders and fakes for codesign and launchd. Whether macOS
  asks for App Management on the first exchange, and whether signing works from
  the LaunchAgent without a Keychain prompt, will show on its first real run.
