# Shipping the iOS app to TestFlight

The pipeline is `.github/workflows/ios-release.yml`. **Every merge to `main`
that changes the iOS app ships it to TestFlight automatically**: the workflow
derives the next version, archives, signs, exports, uploads, and comments
"Shipped in TestFlight <version> (build <n>)" on each issue the shipped pull
requests closed. Nobody bumps a version or pushes a tag by hand. The workflow
never creates tags itself; see "Settings the automatic release needs" for why
that matters.

"Changes the app" means the merge touches something the App Store archive
builds: `ios/WatTracker/WatTracker/**`, `ios/WatTracker/WatTracker.xcodeproj/**`,
`ios/WatTracker/Config/**` or `ios/WatTracker/ExportOptions.plist`. A
test-only (`WatTrackerTests/**`), shared-vector, doc or workflow change does
not ship a build. `APP_PATHS` in `scripts/ios_release.py` is the same list,
and `tests/test_ios_release_workflow.py` fails if the app target in
`project.pbxproj` ever names a file outside it.

Two manual paths remain:

- **An `ios-v*` tag** (repository admins only) is the escape hatch. It ships
  exactly the version it names, whatever changed, and is how to bump the minor
  or major version or to re-ship an unchanged commit before a build expires.
  The tag must be on a commit that is **on `main` with no app change merged
  after it** (in practice: tag the tip of `main`), and its version must be
  **above the last version already shipped** - the newest build in
  TestFlight, which the latest "Shipped in TestFlight" issue comment also
  names. Otherwise the run refuses it before anything is signed:

  ```sh
  git tag ios-v0.2.0
  git push origin ios-v0.2.0
  ```

- **A manual `workflow_dispatch` from `main`** runs the same archive/export
  path as version `0.0.0` without uploading; manual verification is main-only.

`ios-v`, not `v`: `macos-release.yml` and `windows-release.yml` both fire on
`v*`, and a shared prefix would mean every desktop release tag also started an
iOS archive. The release job runs on GitHub's hosted `macos-26` image, with
Xcode 26.6 and the iOS 26.5 SDK selected explicitly. That is the toolchain
Apple requires for App Store uploads after April 28, 2026. The `ios-tests` job
in `cloud.yml` runs on GitHub's hosted `macos-26-intel` runner when iOS or
cloud-contract files change.

## The one-time manual setup, in order

**One thing here can never be automated, and the reason is worth stating once:
the App Store Connect API cannot create an app record.** There is no
`POST /v1/apps`. The API can read apps, manage builds, testers and metadata for
an app that exists, and it can issue certificates and profiles — but the record
itself is created by a human in the web UI, once, and never again.

The certificate is created by the existing Apple API helper, while the new
release-secrets helper loads the owner's already-installed identity into the
GitHub environment. Both are owner-only operations with a yearly expiry; CI
never creates or exports a private key.

Do these in this order. Steps 1 and 2 are on the Apple Developer portal; step 3
is App Store Connect; they are different websites for the same account.

1. **Register the bundle identifier.**
   [developer.apple.com](https://developer.apple.com/account) → Certificates,
   Identifiers & Profiles → Identifiers → **+** → App IDs → App → Description
   `WatTracker`, Bundle ID **explicit**, `com.wattracker.ios`. Leave every
   capability off — the app uses none. Register.

   *You can skip this step.* `-allowProvisioningUpdates` with the API key
   registers the App ID itself on the first archive, which is why the release
   job passes it. Doing it by hand first is still the recommended path, because
   it is what lets the very first `ios-v*` tag actually ship: if the identifier
   does not exist yet, the first run registers it and then fails at the upload
   (step 3 has not happened, so there is no app record to upload to), and a
   second tag is needed. One minute in a web form saves a wasted release.

2. **Create the Apple Distribution certificate and the App Store profile.**

   ```sh
   export ASC_KEY_ID=...        # the 10-character API key id
   export ASC_ISSUER_ID=...     # the account's issuer UUID
   export ASC_KEY_PATH=~/.appstoreconnect/private_keys/AuthKey_$ASC_KEY_ID.p8
   python scripts/ios_distribution_cert.py --create-profile
   ```

   This step used to say the opposite — that the release job issued the
   certificate itself through the API key, and that creating one by hand would
   waste a slot. **That was wrong, and it is why the first attempts at this
   pipeline could not archive.** `-allowProvisioningUpdates` plus an App Store
   Connect API key registers App IDs and creates and downloads *provisioning
   profiles*; it does not issue *certificates*. It cannot: a certificate is a
   private key that Apple never sees, so something local has to generate the
   key and the CSR, and `xcodebuild` will not do that on its own. Left without
   one, automatic signing finds only the account's development certificates and
   the archive fails with one of two messages that both mean "there is no
   distribution identity here":

   > WatTracker has conflicting provisioning settings. WatTracker is
   > automatically signed for development, but a conflicting code signing
   > identity Apple Distribution has been manually specified.

   > "WatTracker" has entitlements that require signing with a development
   > certificate.

   What the script does: generates an RSA 2048 key and a CSR outside any git
   tree, `POST`s the CSR to `/v1/certificates` as `certificateType`
   `DISTRIBUTION` (the modern type; `IOS_DISTRIBUTION` is the legacy name and
   is not needed), converts the returned certificate to PEM, and bundles key +
   certificate + the Apple WWDR intermediate into a `.p12` under a random
   256-bit passphrase. The release-secrets helper then re-exports the selected
   identity for CI, and that secret may contain only the key and leaf. The
   release job installs the pinned public Apple Root CA from
   `.github/certs/AppleIncRootCertificate.cer` and WWDR G3 from
   `.github/certs/AppleWWDRCAG3.cer` before validating the chain. Their SHA-256
   pins are checked before either certificate is imported:
   `b0b1730ecbc7ff4505142c49f1295e6eda6bcaed7e2c68c5be91b5a11001f024`
   for Apple Root CA and
   `dcf21878c77f4198e4b4614f03d696d89c66c66008d4244e1b99161aac91601f`
   for WWDR G3. Neither is fetched at runtime.
   `--create-profile` then creates the `WatTracker App
   Store` provisioning profile against that certificate and the bundle
   identifier — the profile the release job signs with by name.

   The workflow supports the documented WWDR G3 generation for Apple
   Distribution certificates. It verifies the checked-in DER certificate's
   SHA-256 before importing it and never downloads a certificate at runtime.
   To check which generation issued an existing local leaf without printing a
   private key, inspect its issuer:

   ```sh
   openssl pkcs12 -in distribution.p12 -clcerts -nokeys | \
     openssl x509 -noout -issuer
   ```

   The issuer should contain `OU=G3`. `OU=G2`, `OU=G4`, or another generation
   means the leaf does not chain to the pinned intermediate; rotate the
   Apple Distribution certificate through the owner process or request a
   separately reviewed allowlist update. Do not replace the committed
   certificate ad hoc.

   Everything it writes is mode 0600 in `~/.appstoreconnect/`, and it refuses
   to write into a git work tree at all.

   Then load the certificate and the optional production host into CI with the
   owner-only helper. It reads the Apple Distribution identity from the login
   keychain, creates a fresh temporary password, and sends secret values to
   `gh secret set` on stdin. It never prints either value. The first command is
   a safe preview; it does not export or set anything.

   ```sh
   python3 scripts/ios_release_secrets.py --dry-run
   python3 scripts/ios_release_secrets.py
   ```

   The first non-dry run exports every identity from the login keychain, not
   only Apple Distribution identities. macOS may ask for authorization once
   per private key, so expect one prompt per key before the temporary keychain
   is created. The helper then removes
   every imported identity except the one selected above, including expired or
   otherwise invalid identities, and refuses to export unless exactly one
   identity and one private key remain.

   There is one deliberate command-line exposure: macOS `security export` only
   accepts its PKCS#12 wrapping password with `-P`, so the generated source
   password (used for the all-identities export) and final password (used for
   the selected-identity export) briefly appear in the `security export -P`
   argv. The source password also appears in the matching `security import -P`
   argv. The helper never prints these passwords, and all values passed to
   `gh secret set` remain stdin-only. Anyone who can inspect this owner's
   processes during those short-lived commands could see the passwords; use
   the helper only on the owner's trusted Mac.

   If `ios/WatTracker/Config/Production.local.xcconfig` exists, the helper
   validates its `WATTRACKER_API_HOST` and sets `WATTRACKER_IOS_API_HOST` too.
   If it is absent, set that environment secret yourself without putting the
   host in shell history or a command argument:

   ```sh
   read -r WATTRACKER_IOS_API_HOST
   printf '%s' "$WATTRACKER_IOS_API_HOST" | \
     /opt/homebrew/bin/gh secret set WATTRACKER_IOS_API_HOST --env ios-code-signing
   unset WATTRACKER_IOS_API_HOST
   ```

   The workflow accepts only a bare DNS hostname over HTTPS. It rejects an
   empty value, whitespace, a URL/path, malformed DNS, and the placeholder
   `api.wattracker.com` before archiving.

   Before any certificate subject or keychain password reaches the Actions
   command channel, the workflow masks it. Percent signs, carriage returns,
   and line feeds are escaped as `%25`, `%0D`, and `%0A`, respectively,
   because those characters have command-channel meaning. The archive and
   export streams also replace the complete `Signing Identity:` line and
   the certificate's CN/O values, including non-ASCII names.

   **The certificate expires one year after issue** and nothing renews it. The
   certificate script prints the exact date; put it in a calendar. See "Rotating the
   distribution certificate" below.

   The script refuses to create a second certificate unless you pass `--force`,
   which is the one true part of the old advice: Apple caps distribution
   certificates at two or three per account, and a spare burned here is one you
   cannot create when you need it.

3. **Create the App Store Connect app record.**
   [appstoreconnect.apple.com](https://appstoreconnect.apple.com) → Apps → **+**
   → New App.
   - Platform: **iOS**
   - Name: `WatTracker` (must be unique across the entire App Store; if it is
     taken, pick another — the name here is the App Store listing name, not the
     name on the home screen, which comes from `CFBundleDisplayName`)
   - Primary Language: English (U.S.)
   - Bundle ID: `com.wattracker.ios` — it appears in this dropdown only if
     step 1 or a previous archive registered it
   - SKU: any string unique within the account; `wattracker-ios` is fine. It is
     internal, never shown to anyone, and cannot be changed later.
   - User Access: Full Access

4. **Push the first tag.** The automatic release counts from the latest
   `ios-v*` tag, so one must exist. From then on, merges ship by themselves.

## The owner's release sequence

After the workflow changes have merged, use this order for the first safe run
and every later release:

1. From the owner's Mac, run `python3 scripts/ios_release_secrets.py --dry-run`,
   review the identity and host it will use, then run the helper without
   `--dry-run`. If no `Production.local.xcconfig` is present, set
   `WATTRACKER_IOS_API_HOST` with the stdin-only command above.
2. In App Store Connect, confirm the `WatTracker` app record has bundle ID
   `com.wattracker.ios`, and add the intended internal testers. Internal
   testers need App Store Connect access and do not need beta review.
3. From the `main` branch, dispatch **iOS TestFlight release** once with the
   default `diagnose_signing` setting. This hosted-runner test archives and
   exports but does not upload; inspect the first failing step and its
   diagnostic if it fails. Manual verification is main-only.
4. When the test-mode run is satisfactory, merge the app change to `main` (or,
   for the very first release or a minor/major bump, push an `ios-v*` tag such
   as `git tag ios-v0.1.0 && git push origin ios-v0.1.0`).
5. Wait roughly 10–30 minutes for Apple's processing. Then install the build
   through the TestFlight app and verify the app reaches the production cloud.
6. To invite riders who are not on the App Store Connect team, create an
   external testing group and submit the first build for Apple's one-time Beta
   App Review. Do not treat internal tester availability as evidence that
   external testing is approved.

### Export compliance, which will stop the first build

App Store Connect asks an export-compliance question about encryption before a
build can be distributed to any tester, and it asks it per build unless the app
answers it in advance. wattracker's iOS app uses HTTPS and CryptoKit P-256
signatures for request authentication, which is the use case Apple's
`ITSAppUsesNonExemptEncryption = false` declaration covers. The
declaration is checked into both source plists, so App Store Connect can use
the answer for every uploaded build.

## Settings the automatic release needs

Repository settings, owner-only, **in this order**. None of them is changed by
the workflow, and the workflow is safe to merge before either: until step 2,
the `ios-code-signing` environment's required reviewer still has to approve
every release, so nothing ships unattended.

1. **Land #478 and its `main` ruleset first.** Once the reviewer is gone, a
   merge to `main` runs code with the signing secrets, so the merge-time
   code-owner gate is what stands between a pull request and those secrets.
2. **Remove the required reviewer from the `ios-code-signing` environment.**
   Keep its deployment-branch policy (`main` and `ios-v*`) as it is; that
   policy is what confines the signing secrets to those two refs.

Nothing else. In particular, leave the "iOS release tag policy" ruleset
exactly as it is: admin-only creation, update and deletion of
`refs/tags/ios-v*`.

**Why the tag ruleset is part of the signing boundary.** With no reviewer,
code reaches the signing secrets only through the two refs the environment
admits: (a) `main`, gated by the code-owner ruleset, and (b) `ios-v*` tags,
which only admins can create. If anyone else can create an `ios-v*` tag, a
write collaborator can push a branch workflow holding `contents: write`, use
its `GITHUB_TOKEN` to tag a commit carrying an altered `ios-release.yml`, and
`workflow_dispatch` the workflow on that tag (a dispatch made with
`GITHUB_TOKEN` does start a run). The tag matches the environment's policy, so
that unreviewed code receives the `.p8` and the `.p12`. **Do not add a bypass
actor of any kind to that ruleset** (GitHub Actions included), and do not give
any workflow a path to create `ios-v*` tags. This workflow holds no
`contents: write` for that reason, and its versions never depend on a tag
being written.

## Credentials

They live in the **`ios-code-signing`** GitHub *environment* on this
repository, not in repository-wide secrets, so only a job that declares
`environment: ios-code-signing` can read them. Seven secrets:

| Secret | What it is |
| --- | --- |
| `APPLE_TEAM_ID` | The 10-character Apple Developer team identifier |
| `APP_STORE_CONNECT_KEY_ID` | The 10-character App Store Connect API key id |
| `APP_STORE_CONNECT_ISSUER_ID` | The account's issuer UUID |
| `APP_STORE_CONNECT_PRIVATE_KEY` | The full PEM contents of the `.p8`, newlines included |
| `IOS_DIST_P12_B64` | The distribution certificate and its private key, as a base64 `.p12` |
| `IOS_DIST_P12_PASSWORD` | The random passphrase protecting that `.p12`, with no trailing newline |
| `WATTRACKER_IOS_API_HOST` | The bare production cloud hostname, without scheme, path, port, or whitespace |

The distribution pair is the actual signing key, and it is the most sensitive thing
in this list: the API key can be revoked and replaced in a minute, while the
distribution key signs everything the account ships and is capped at two or
three per account. `IOS_DIST_P12_PASSWORD` must be stored with **no trailing
newline** — `gh secret set` stores stdin verbatim, and a stored `"<hex>\n"`
makes `security import -P` fail on the runner with "wrong password" for a
reason nobody would ever find.

**None of those seven values appears anywhere in this repository, and none may.**
This repository is public. A team identifier and a key id are account
identifiers: once one is in a git history on github.com it is public
permanently, and unlike the key itself it cannot be rotated. That is why
`DEVELOPMENT_TEAM` is empty in `Config/Base.xcconfig`, why
`ios/WatTracker/ExportOptions.plist` has no `teamID` key, and why the release
job builds its export options into a temporary copy at run time.

The private key reaches the runner as a file in `$RUNNER_TEMP`, created under
`umask 077`, and is removed by an `if: always()` step. It is never written to
the workspace, never to `DerivedData`, and never uploaded.

### Rotating the API key

Do this if the key leaks, if the person who created it leaves, or on whatever
schedule you decide — there is no expiry, which is exactly why a schedule is
worth having.

1. App Store Connect → Users and Access → **Integrations** → App Store Connect
   API → **+**. Name it, give it the **App Manager** role. Download the `.p8`
   **immediately**; Apple will not offer it a second time.
2. Update `APP_STORE_CONNECT_KEY_ID` and `APP_STORE_CONNECT_PRIVATE_KEY` in the
   `ios-code-signing` environment. `APP_STORE_CONNECT_ISSUER_ID` does not change
   — it identifies the account, not the key.
3. Push a tag and confirm a build reaches TestFlight.
4. Only then, revoke the old key in the same Integrations page.

Keep the local copy at `~/.appstoreconnect/private_keys/AuthKey_<KEYID>.p8`,
mode 600, if you want to run `xcrun altool` by hand. The release job
deliberately does **not** read that directory — it passes `--p8-file-path`
explicitly, so a job can never silently authenticate with a credential that
happens to be sitting in the runner user's home directory.

### Rotating the distribution certificate

**This one has a deadline.** An Apple Distribution certificate is valid for one
year from issue. Nothing renews it, nothing warns you, and the failure when it
lapses is a red release job — the archive cannot find a valid identity — at the
moment you wanted to ship. Put the expiry date the creation script printed in a
calendar, with a reminder a month early.

Rotate early rather than on the day, and in this order. Both the old and the
new certificate can be valid at once, which is what makes the order safe:

1. `python scripts/ios_distribution_cert.py --force --create-profile`. `--force`
   is needed because the account still has the old certificate; the script
   refuses without it precisely so this is a decision and not an accident.
   `--create-profile` reissues the App Store profile against the new
   certificate — a profile embeds the certificates it accepts, so an old
   profile will not validate a new signature.
2. Update `IOS_DIST_P12_B64` and `IOS_DIST_P12_PASSWORD` in the
   `ios-code-signing` environment, with the two piped `gh secret set` commands
   the script prints.
3. Push an `ios-v*` tag and confirm the build reaches TestFlight.
4. **Only then**, revoke the old certificate in the developer portal
   (Certificates, Identifiers & Profiles → Certificates). Revoking first would
   invalidate the profile the current pipeline signs with and leave you with no
   working path and a deadline.

The same order applies if the key leaks, with one change: revoke immediately at
step 1 and accept the outage, because a leaked distribution key can sign
software as this account until it is revoked. Builds already on TestFlight are
unaffected — revocation does not invalidate a signature Apple already accepted.

Two things that are *not* rotation. Renewing the App Store Connect API key does
not touch the certificate; they are independent credentials with independent
lifetimes. And re-running the release job does not renew anything — the
workflow only ever imports the certificate it is given.

## Versions and build numbers

The release job sets both version numbers on the `xcodebuild` command line;
nothing on disk changes.

**`CFBundleShortVersionString`**, the marketing version:

- On a **tag** push, it is the tag: `ios-v0.1.0` → `0.1.0`. A tag that is not
  one to three dot-separated integers after the prefix is rejected before
  anything secret is in scope.
- On a **merge to `main`**, it is the latest `ios-v*` tag reachable from the
  commit, with its patch number increased by the number of first-parent
  commits since that tag that change the app (at least one). On `main` every
  pull request is one merge commit, so in the normal flow this is simply the
  previous release plus one: `ios-v0.1.9` → `0.1.10`.

  The workflow never writes tags, so the latest tag is the last one an admin
  pushed and automatic releases count forward from it: with `ios-v0.1.9`
  latest, three app merges ship 0.1.10, 0.1.11 and 0.1.12. The version is a
  function of the commit alone, so a re-run of the same commit gets the same
  version. A number can be skipped when two merges ship as one build (see
  "Back-to-back merges"). It assumes `main` is append-only, which the `main`
  ruleset enforces.

  A merge whose commit already carries an `ios-v*` tag does not ship again;
  that tag's own run ships it.
- **A manual tag cannot ship out of order.** Because the tags lag behind
  the automatic releases, the `plan` job refuses a tag, before the signing job
  starts, when:
  - its commit is not on `main` (`ios-v0.2.0` on an unmerged hotfix would
    ship, and then `main` would ship 0.1.13 after it);
  - an app change has been merged to `main` after its commit (the automatic
    release has already shipped past it, so it would put an older build on
    top; this is also what stops a re-run of an old tag run); or
  - its version is not strictly above the highest version the automatic
    release can already have shipped, at the tagged commit and at the tip of
    `main` (pushing `ios-v0.1.10` after 0.1.12 shipped would ship 0.1.10 again
    and make the next merge ship 0.1.11).

  The checks fail closed if the checkout lacks `main`. The error says which
  rule failed and, for the last one, the version to beat; delete the refused
  tag and tag the tip of `main` with a higher version.
- On a **manual dispatch**, it is `0.0.0`, and nothing is uploaded.

**`CFBundleVersion`**, the build number, is `<run_number>.<run_attempt>`.

App Store Connect **rejects** an upload whose build number it has already
accepted for that version string, and it rejects it after the archive, the
export and the upload have all run. `run_number` never repeats and is shared by
every trigger of the workflow, so build numbers increase strictly across
merges, tags and versions. `run_attempt` is there for the specific case of
re-running a failed run from the Actions UI: that keeps `run_number`, so
without it a re-run would send Apple the exact build number it just refused
and fail for a reason unrelated to the original failure.

The consequence: the build number is a property of the CI run, not of the
commit. Re-releasing the same commit produces a different build number, which
is correct.

### Re-running a release

**Only re-run the newest release run.** "Re-run failed jobs" keeps the
original `plan` job's result and goes straight to signing, so the version and
the checks above are not recomputed. Re-running an older failed run after a
newer one has shipped would upload an older version on top of a newer one.
To recover an older failed release, do not re-run it: merge the next app
change (it ships everything up to it), or have an admin tag the tip of `main`
with a version above the newest build in TestFlight.

### Back-to-back merges

The workflow's concurrency group allows one release running and one waiting
per trigger kind, and never cancels a running one, so nothing is ever cut off
mid-upload. When a third release queues, GitHub cancels the waiting one: the
newest merge supersedes an older one that has not started. A release that has
already started is left to finish and upload; the extra TestFlight build that
costs is harmless.

Tag releases have their own group, so a merge can never cancel a waiting tag
release. A tag run and a merge run can therefore overlap; they cannot collide
at App Store Connect, because their build numbers differ.

### Issue comments

After a successful upload a separate job, with `issues: write` and no access
to the signing environment, comments "Shipped in TestFlight <version> (build
<n>) via #<pr>." on each issue closed by a pull request the build ships. The
pull requests are the newest 30 merge commits that change the app between the
latest `ios-v*` tag and this commit, each resolved through its
`closingIssuesReferences`. Because no tag is written per release, consecutive
ranges overlap; the workflow recognises its own earlier comments, so each
shipped pull request is reported once, by the first build that contains it.
This build's own pull requests are always the newest in the range, so the
30-commit window only matters for a pull request whose own comment failed
more than 30 app merges ago: it is not retried. A failure here never fails
the release.

## TestFlight builds expire after 90 days

This is the thing that surprises people. A build uploaded to TestFlight stops
being installable **90 days after upload**, for internal and external testers
alike. There is no extension, no renewal, and no setting. The counter starts at
upload, not at first install, so a build that sat in processing for a day is a
day closer to expiry when a tester first sees it.

**Re-issuing is just cutting another release.** Any merge that changes the
app does it automatically, and the new build gets a fresh 90 days. If nothing
in the app changed, an admin pushes an `ios-v*` tag on the current `main`
commit, one patch above the newest build in TestFlight (the `plan` job
refuses anything lower) — the build number differs by construction, so Apple
accepts it.

Two practical notes:

- Internal testers (up to 100, all with App Store Connect access on the
  account) get builds as soon as processing finishes, with no review. External
  testing needs a Beta App Review for the first build of a version.
- Expiry is per build, not per app. Older builds expiring does not affect a
  newer one.

## What the release job does, step by step

0. A `plan` job on `ubuntu-latest`, with `contents: read` and no secrets,
   decides whether the run releases, computes the version, and refuses a
   manual tag that would ship out of order
   (`scripts/ios_release.py plan`).
1. Checks out the release commit with `persist-credentials: false`.
2. Re-validates the planned version and derives the build number from the
   run. Nothing secret is in scope yet, so a malformed version fails before
   any credential is written to disk.
3. Validates the secret-backed production API hostname. This happens before
   the archive and rejects an empty value, whitespace, a URL/path, malformed
   DNS, or the placeholder `api.wattracker.com` without printing the host.
4. Runs the Swift test suite on an available iOS Simulator. If the selected
   image has an installed runtime and device type but no device, the workflow
   creates one. A manual dispatch with no simulator performs an unsigned
   iOS-device SDK compile; a release event fails rather than using that
   fallback. The `ios-tests` job in `cloud.yml` remains the Swift test check on
   hosted `macos-26-intel`.
5. Writes the `.p8` to `$RUNNER_TEMP` under `umask 077`, verifies it parses as
   a private key, and templates `teamID` into a temporary copy of
   `ExportOptions.plist`.
6. Decodes `IOS_DIST_P12_B64` into `$RUNNER_TEMP`, creates a keychain with a
   random password, `security import`s the certificate into it with `-x` (not
   extractable), runs `set-key-partition-list` so `codesign` does not block on
   a GUI prompt, puts that keychain first in the search list, deletes the
   temporary certificate files, and asserts an `Apple Distribution` identity
   actually landed. It reports missing/empty secrets, invalid base64, a p12
   that cannot be opened with its password, a non-Apple-Distribution identity,
   an expired certificate, and a team mismatch without printing key material.
   The job keychain contains the checked-in, SHA-256-pinned Apple Root CA and
   WWDR G3 chain. The release job runs on a disposable GitHub-hosted VM rather
   than the owner's laptop, but cleanup remains unconditional.
7. `xcodebuild archive` for `generic/platform=iOS`, with **manual** signing:
   `CODE_SIGN_IDENTITY="Apple Distribution"`,
   `PROVISIONING_PROFILE_SPECIFIER="WatTracker App Store"`, and
   `OTHER_CODE_SIGN_FLAGS="--keychain …"` pinning `codesign` to the job's own
   keychain. Because the complete leaf/WWDR/root chain is imported there,
   SecTrust always consults the system roots, and this import adds no trust settings. `-allowProvisioningUpdates` and the three `-authenticationKey*`
   flags are still there, now doing the one job they can do: registering the
   App ID and downloading that profile from the portal, so it is neither
   installed on the runner nor carried as a secret.

   Manual rather than automatic, and this is the part that took the longest to
   get right. Xcode decides development-vs-distribution for *automatic* signing
   from the target's `ProvisioningStyle` attribute in the `.pbxproj`, and this
   project deliberately has none — every signing setting lives in
   `Config/Base.xcconfig` so that a credential-less clone still builds for a
   simulator. With nothing to read, automatic signing resolves to development
   and the archive fails with one of the two messages quoted in step 2 of the
   setup, *even once a distribution certificate exists*. Naming the profile
   removes the guess, and an explicit profile is what a CI job wants anyway.

   The signing settings from `Config/Base.xcconfig` — which ad-hoc sign — are
   overridden here on the command line and nowhere on disk.
8. `xcodebuild -exportArchive` with the templated options, then asserts no
   `.p8` ended up inside the archive or the export. The export **re-signs**, so
   it needs the signing keychain too — which is why the cleanup that deletes it
   is at the end of the job and not straight after the archive.
   `ios/WatTracker/ExportOptions.plist` names the same profile the archive used
   (`signingStyle` `manual`, `provisioningProfiles` mapping
   `com.wattracker.ios`); a mismatch there re-signs with something else and is
   not caught until Apple rejects the upload.
9. On a merge or a tag but never a dispatch, `xcrun altool --validate-app`,
   then `--upload-app`. Validation first because it is where a missing app
   record surfaces in seconds rather than after a full upload.
10. An `if: always()` step restores the keychain search list, deletes the
   signing keychain, and removes the API key, the templated plist, the archive,
   the export and both DerivedData trees — and fails the job if either the
   keychain or the key directory survives. The VM is discarded after the job,
   but this cleanup is still required for deterministic failure handling and
   protects any workspace or diagnostic state retained while the job is
   running.
11. After a successful upload, a `notify` job comments on the closed issues
   (see "Issue comments").

**No `.ipa` is uploaded as a build artifact, on purpose.** A
distribution-signed `.ipa` embeds `embedded.mobileprovision`, whose
`TeamIdentifier` is the team id, and the signing certificate's subject carries
it too. Artifacts on a public repository are downloadable by anyone, so
publishing the `.ipa` would publish the one identifier the rest of this design
keeps out of the tree. Nothing needs it: the build's destination is TestFlight.

## Reading a failure

- `No App Store Connect app record` / `The bundle ID could not be found` at the
  validate step — the one-time setup above has not been done, or the bundle id
  in the record does not match `com.wattracker.ios`.
- `WATTRACKER_IOS_API_HOST is missing, empty, or contains whitespace` — the
  owner did not set the environment secret, or pasted a value with a newline.
  Run the helper from the owner's Mac, or use the stdin-only command above.
- `WATTRACKER_IOS_API_HOST must be a hostname` / `must not be the placeholder`
  — store only the production DNS name, without `https://`, a path, port, query,
  whitespace, or the checked-in placeholder `api.wattracker.com`.
- `did not parse as a private key` — `APP_STORE_CONNECT_PRIVATE_KEY` was pasted
  without its newlines or without the BEGIN/END lines. It must be the file's
  full contents.
- `The ios-code-signing environment did not supply the signing credentials` /
  `... did not supply the distribution certificate` — the job lost its
  `environment:` declaration, or a secret was renamed.
- `The distribution certificate secret is not valid base64` — recreate the
  secret with `scripts/ios_release_secrets.py`; do not paste wrapped or
  truncated base64.
- `The distribution certificate p12 could not be opened; check its password` —
  the p12 password secret does not match the exported identity, or the p12 is
  not a readable PKCS#12 file. The helper sets both values together and sends
  them to GitHub over stdin.
- `The distribution certificate is expired` — create or rotate the Apple
  Distribution certificate before another release.
- `The distribution certificate team does not match APPLE_TEAM_ID` — the
  selected identity belongs to a different Apple Developer team; select the
  correct identity and refresh the secrets.
- `The distribution certificate p12 contains no Apple Distribution identity` —
  the selected/exported identity was development or otherwise did not import
  as a valid Apple Distribution identity. The workflow never prints private
  key material while making this distinction.
- `SecKeychainItemImport: MAC verification failed during PKCS12 import (wrong
  password?)` or `Unknown format in import` at the import step — the `.p12` was
  built with OpenSSL 3's defaults. macOS's `security` tool understands only the
  legacy PKCS#12 algorithms; rebuild with `-keypbe PBE-SHA1-3DES -certpbe
  PBE-SHA1-3DES -macalg sha1`, which is what `scripts/ios_distribution_cert.py`
  does. `MAC verification failed` is also what a trailing newline in
  `IOS_DIST_P12_PASSWORD` looks like. `Unknown format in import` has one other
  cause worth knowing when reproducing this by hand: `security import` picks
  its format from the file *extension*, so a `.p12` saved under any other
  suffix is rejected unmodified. The workflow always writes `.p12`.
- `No Apple Distribution identity landed in the signing keychain` — the `.p12`
  decoded, but no identity in it chains to a trusted root inside the job's
  keychain. `find-identity -v` lists only *valid* identities, and validity
  needs the whole chain.

  Check the bundled intermediate before you suspect the certificate itself.
  Apple has issued several generations of the WWDR intermediate (G2..G6) that
  all share one common name and differ only in the OU, and bundling the wrong
  generation fails exactly here: the import step still reports `1 identity
  imported. 1 certificate imported.`, and the identity is still invalid because
  nothing in the keychain issued it.

  This is invisible on a developer machine. A local check passes because
  `login.keychain-db` is in the search list and already holds every generation
  the machine has ever used, so the chain resolves from there rather than from
  the `.p12`. To reproduce what CI sees, take the login keychain out of the
  search list — `security list-keychains -d user -s "$keychain"` with nothing
  else — and restore the full previous list afterwards, which on a real
  workstation is usually more than just `login.keychain-db`.

      openssl x509 -in ~/.appstoreconnect/wattracker-dist.pem -noout -issuer

  names the generation that must be in the `.p12`;
  `scripts/ios_distribution_cert.py` now selects on that issuer and refuses to
  build a `.p12` around any other one.

  A development certificate in the `.p12` produces the same message, but it is
  the rarer cause.
- `conflicting provisioning settings` or `has entitlements that require signing
  with a development certificate` at the archive — the signing settings drifted
  back to `CODE_SIGN_STYLE=Automatic`. See step 6 above; automatic signing
  cannot work for this project.
- The archive hangs at `CodeSign` until the job times out, with no error — the
  `set-key-partition-list` call did not run or did not take, and `codesign` is
  waiting on a keychain-access dialog nobody can click.
- `Your account does not have permission to create a new certificate` /
  a 409 from `/v1/certificates` — the account is at Apple's distribution
  certificate cap. Revoke an expired one in the portal first.
- A duplicate-build-number rejection should be impossible. If it happens, the
  workflow was re-run in a way that reused `run_number` and `run_attempt`
  together; cut a new tag.
- `Tag 'ios-v…' is not above X` in the `plan` job — the tag is at or below a
  version the automatic release may already have shipped. Delete the tag and
  push one above X.
- `Tag 'ios-v…' is not on main` / `is behind main` in the `plan` job — the
  tagged commit is unmerged, or app changes have shipped from `main` since it.
  Delete the tag and tag the tip of `main` instead.
- `No ios-v* tag is reachable from this commit` in the `plan` job — the
  automatic release has nothing to count from. Push one release tag by hand.
- A merge to `main` that should have shipped did not start a run — check that
  it touched one of the app paths at the top of this page. GitHub also stops
  matching path filters after a push's first 300 changed files. Push an
  `ios-v*` tag to ship it by hand.
