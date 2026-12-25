# Multi-agent working agreement

Two agents work on this repo concurrently (a Claude Code session and another
agent in a separate terminal). These rules exist because we have already had
three incidents from violating them: entangled uncommitted trees, a stale
server process wiping a migrated live DB, and — on 2026-08-13 — a rebase onto
a stale `origin/main` that force-pushed away three merged security fixes, a
test file and a tracked document.

The third incident is why the two rules below are stated as loudly as they
are. Nothing about that work was wrong except its base: `origin/main` in that
clone was 22 hours old.

## Fetch before you rebase or branch

```sh
git fetch origin && git rebase origin/main
```

Not `git rebase origin/main` on its own. A remote-tracking ref is a cache; it
is only as current as your last fetch. Rebasing onto a stale `origin/main`
silently replays an old lineage and drops everything that landed in between,
and the result looks like a clean rebase.

Before pushing a branch someone else may have touched, confirm the remote is
where you think it is:

```sh
git fetch origin && git log --oneline origin/<branch> -1
```

## Branch ownership is exclusive

A branch has exactly one owner: whoever created it. **Nobody else pushes to
it — including the integrator.**

If the integrator needs to change another agent's branch, they cut their own
branch from it and open a PR, or they ask the owner. Rewriting someone else's
branch is how reviewed work gets destroyed: the second agent's own history is
not visible to the pusher, so a force-push cannot be checked against it.

`--force-with-lease=<branch>:<sha>` against an explicitly stated SHA, never a
bare `--force`. If the lease fails, stop and look — do not retry harder.

A `pre-push` hook backing this up ships in `scripts/hooks/`. Install it in
every clone, first thing:

```sh
scripts/hooks/install.sh
```

It refuses direct pushes to `main`, and it refuses a rewrite of a shared
branch that would drop remote work with no counterpart here — naming the
commits it would have stranded. A rebase is not such a rewrite: replaying your
own commits onto merged `main` loses nothing, and the hook lets it through.

It judges by patch content, and that is not the same as identity. It can miss
a remote commit whose changes exist here under a different author or message,
and it does not look inside merge commits, so a conflict resolution recorded
only in one is not seen. In the other direction, an amend or a squash of your
own commits will trip it; read the list it prints, and if the work is already
in what you are pushing, `--no-verify` is the intended answer.

The hook cannot check the lease. Git hands `pre-push` only ref names and
shas on stdin, never the command line, so `--force-with-lease` is invisible to
it and stays a convention you keep rather than a rule it enforces. It judges
the shas instead, which catches the same mistake from the other end.

It is a guardrail against an honest mistake, not a control — `--no-verify`
bypasses it, and that is fine, because the failure being prevented is a
reflex, not an adversary. PR merges go through the GitHub API and are
unaffected.

## Never name a branch after a closed issue

Once an issue's work is merged, its branch is dead. Anything re-derived from
that branch's original base re-adds commits that already landed, which is how
`agent2/issue59` produced add/add conflicts against `main` twice while
carrying a feature that had nothing to do with issue #59.

Name a branch for the work it carries, and cut it from current `main`.

## Worktrees — never share a checkout

- **Integrator (Claude session):** the primary checkout, branch `main`.
- **Second agent:** a separate linked worktree (e.g. `../wattracker-agent2`),
  branch `agent2/work` (or `agent2/<feature>` branches cut from `main`).
- Never edit files in the other agent's worktree. Never leave work-in-progress
  in a tree you don't own.

## Commit identity — set this in every clone and worktree, first thing

This repo is **public**, and its history was deliberately rewritten once to
strip the owner's personal identity — so treat every commit as if it will be
published, because it is, and it must not re-expose the address.
The machine's *global* git config still
carries a personal address, so any clone that doesn't override it locally
re-publishes that address in every commit. This has already happened once.

**Use a distinct name per agent, and a noreply address always.** Both agents
authenticate to GitHub as the same account, so the commit *name* is the only
thing that says who did the work. When every clone committed as
`wattrackerboss`, identifying which agent force-pushed a branch required
finding the other clone's reflog on disk — the account, the PR author and the
commit metadata were all identical.

Run inside each clone/worktree, before your first commit:

```sh
# integrator / primary checkout
git config user.name  wattrackerboss
git config user.email wattrackerboss@users.noreply.github.com

# second agent's clone
git config user.name  codex
git config user.email codex@users.noreply.github.com

git config user.email   # verify — must print a noreply address
```

The email must always be a `@users.noreply.github.com` address. The name is
free to differ and should.

Repo-local on purpose; do not touch the global config. Before pushing, check
your unmerged commits:

```sh
git log --format='%h %an <%ae> | %cn <%ce>' origin/main..HEAD
```

If any commit shows a personal address, fix it *before* it reaches `main` —
`git rebase origin/main --exec 'git commit --amend --no-edit --reset-author'`
— then force-push your `agent2/*` branch. Never rewrite commits already on
`main`.

## Integration

- Only the integrator pushes to `main`. The second agent commits to its
  `agent2/*` branch, pushes it, and reports "ready to merge".
- Before any merge to `main`: full suite green — `.venv/bin/python -m pytest`
  (run from the repo root; the venv lives in the main worktree).
- Rebase `agent2/*` on `main` before handing off if `main` has moved.

## Schema changes (serialize these)

- `SCHEMA_VERSION` in `wattracker/db.py` and the `_MIGRATIONS` chain are a
  shared sequence. Two branches must never both introduce the same version
  number. Announce a bump before starting it; if `main` gains a version while
  your branch is in flight, renumber yours on rebase.
- Migrations are in-place (`ALTER`/`CREATE`), never drop/recreate.

## Live server and live DB (single owner: the integrator)

- Live data: `~/.wattracker/wattracker.db`. Only the integrator migrates it,
  restarts the server (`./scripts/restart.sh`), or writes to it.
- The second agent tests against a scratch DB in a temp dir — never against
  `~/.wattracker`.
- Restart protocol (integrator only): back up the live DB, kill **every**
  running server process (old code holding a stale schema in memory has wiped
  the DB before), then start from pushed `main` only — never from a tree with
  uncommitted schema changes.

## The work queue — take the top unblocked item

Pick work from this list, top down. Do not pick by interest, and do not start
something not on it without saying so first. The order is not arbitrary:
each entry says what it unblocks, and taking them out of order produces
branches that cannot be verified or merged.

The list gives the **order**. GitHub gives the **state** — always
`gh issue view <n>` before starting, because an issue's body gets amended
(#234's scope grew a whole section after it was filed) and its labels move.
If the two disagree, GitHub wins and the queue is stale; say so.

**Keychain safety, mandatory.** This machine's real Keychain holds the
owner's credentials, and a mutation run here once hung pytest on a Keychain
prompt (#369, fixed by #371). For any run where code under test might reach
`keyring` (above all, mutation runs that revert a guard), put a fake `keyring`
module that raises on use into `sys.modules` before import, set
`PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring`, and pass
`--timeout=120`. Never answer a Keychain prompt.

**Prove tests by mutation locally, never on the PR branch.** Break the
behaviour, show the test go red, revert, and list the results in the PR body.
Pushing "test: mutate …" commits to a PR branch lands deliberately broken
states on `main` when the PR is merge-committed. Four such commits are on
`main` from #358 and #356 (`a04e344`, `95a6bb2`, `8d1a582`, `892b345`); if
`git bisect` lands on one, `git bisect skip` it.

1. **#517: cloud RPE apply hardening (Python). (PR #519)** Spec in the issue body: a savepoint
   around the write in `apply_cloud_rpe_edit`, so a rejected or conflicting edit undoes any
   FTP feedback rollback, and a single `pulled()` call when `get_cloud_sync_state` fails, so
   the retry backoff is kept. Both come from the #512 security review. No schema change.
   Desktop side only. Light security review.

2. **#520: re-check edit submitters after the queue update (Python).** Spec in the issue
   body, from the #515 security review: a device revoked mid-pull can deliver all its
   pending edits (up to 50), not one; plus a 500-vs-503 nit. Cloud server only
   (`wattracker/cloud/edits.py`), no overlap with #517's desktop files. No schema change.
   Light security review.

3. **#494: set a ride's RPE from the mobile app on the local backend.** Unblocked:
   #495 merged as PR #503 and #498 as PR #504. The spec is the integrator's two comments on the issue.
   The activity RPE route becomes the single explicitly connector-writable
   route, and the plan and standalone RPE routes refuse connector sessions. Flag the PR for
   security review.

4. **#502: iOS RPE editing on the cloud backend.** After #494 merges
   ("one iOS issue at a time"). #510 landed via #515, so its in-memory backend no longer deadlocks. #500's API contract is on `main`. The design,
   the slice order and the owner's deploy step (S5) are in umbrella #497. Cloud-applied
   ratings feed FTP exactly like desktop ratings (#501 Addendum 4, which reversed C2).

5. **#249: rotating full-suite test flakes. Still not a local-runs job.**
   Nothing has changed since the re-scope. 21 consecutive clean local full
   suites stand against zero reproductions. Both known instances came from
   **taksmon's machine**. **The next step is taksmon's log and his exact
   invocation.** Until he provides them, skip this item rather than spending
   runs on it.

**Done (landed, off the active list):** #427 via #441, #429 via #439 and #442,
#437 via #440, #438, and #443 (closed), #451 via #453 (rolling
preview verified on `preview-latest` 2026-10-27), #464 via #471, #479 via #489, #487 via #490, #498 via #504, #499 via #505, #500 via #509, #495 via #503, #501 via #512
(`SCHEMA_VERSION` 39: applied cloud RPE edit ledger; C2 reversed by Addendum 4), and #510 via #515
(follow-up #520 filed from its security review).

**An item with an open PR stays on this list until the PR merges**, marked with
its PR number. Dropping it while it is in flight makes it invisible if the PR is
closed or abandoned.

**#249 stays skipped** pending taksmon's log and invocation. Once items 1-4 are done the queue is empty. Do not pick up unlabelled issues or anything
below on your own. Say the queue ran out rather than inventing scope.

**Not codex work, do not start:**

- **#258, #281, #161, #162, #163, #247** are open *only* for a physical-device
  check, which no agent can perform. Their code is on `main`: #258's two
  origin test vectors landed in #301, and #281's local-first selection landed
  in #295 (`0546364`).
- **#264** waits on #194 (Android network client). #302 closed it by accident;
  it was reopened. Its Android half is taksmon's.
- **#339** is CLOSED (2026-09-26): the owner ran `scripts/migrate_budget_hook.py`
  (#380), and the end-to-end drill passed (disable to 503 in 29s, clear to 404 in
  26s). **#168** still waits on its Layers 1-2 (Azure Policy denies and
  threshold wiring), which are owner decisions.
- **#170**'s code is merged (#357, then #382 at `e0a08be`). What remains is the
  owner turning `enableAccountWipe` on, redeploying, and proving a live wipe
  on a throwaway rider.
- **#163**'s device check is additionally blocked on #384 (item 1).
- **#102, #217, #242** wait on live-deployment evidence (a real enrolment and
  a week of real use), not on code.
- **#322** (deregister the Windows-TT self-hosted runner) is taksmon's
  machine, so it routes to him.

**Infrastructure work cannot be self-verified — say so in the PR.** Codex
cannot run `az bicep build` (the compiler fetch from `aka.ms` is blocked in its
environment), and cannot run `validate`, `what-if` or `create`, which need the
owner's subscription and the untracked `infra/azure/main.local.bicepparam`. State
plainly what was and was not run. Never imply Azure-side verification. The owner
runs the Azure commands and reports back; that is the gate for every infra change.

**The cloud is DEPLOYED and serving.** Phase 3 completed 2026-09-19: 39
resources, both container apps live, and
`python -m wattracker.cloud.admin list-installations` returns
`{"installations": []}` against the real deployment — so the operator token,
the admin routes, the managed identity and the storage RBAC all work together.
The budget kill switch is proven end to end since 2026-09-26 (#339). Real spending is bounded by the container apps' `minReplicas: 0` /
`maxReplicas: 1` regardless.

**Two deployment traps worth knowing before touching anything here.** The
pinned image digest does not track `main` — the first deploy silently ran a
five-commit-old image with no admin routes at all (#333, PR #338 adds a
checker). And `validate` and `what-if` both pass clean immediately before a
`create` that fails on a custom role's data actions, because those are only
checked when the role is written (#330).

**Done since this list was last written (2026-09-19 → 09-25).**
- **#360** merged as PR #368 (`0b66aee`). iOS zone rows now render the
  payload's `duration` string when present and fall back to
  `ZoneFormatting` only when it is absent; ride-card call sites are
  unchanged. Reviewed ready: the mutation proof showed both the
  always-formatter and the payload-with-placeholder-fallback variants going
  red. Full suite green on `main` at `0b66aee` (3393 passed, 90 skipped; the
  one `test_gh_resolution_uses_arm64_homebrew_path` failure is this sandbox
  lacking a real `/opt/homebrew/bin/gh`, unrelated to the merge).
- **#361 / PR #366 reviewed, found not ready** — see item 2 above. Also
  **exposed and filed #369**, now item 1: an unpatched `enroll` under
  mutation testing reached the real macOS Keychain and blocked pytest on an
  authorization prompt. Neither issue is closed; PR #366 needs rework and
  is unmerged.

**Done since this list was last written (2026-09-25 → 09-26).**
- **#374** merged as PR #378 (`99788a7`). `KeyringBackend` now goes through
  `credstore._keyring()` instead of importing `keyring` directly, so a
  plaintext or fail backend — or a non-WinVault backend on Windows — is
  rejected before any cloud credential write, matching the local store's
  existing rule. The #371 disabled-keyring guard test is now parametrised
  over `"0"`, `"false"` and `"no"`. Read directly against the PR's own base
  (two-dot, not three-dot): only `wattracker/cloud/credentials.py` and its
  test file changed. It was merged by an automated routine without
  the security review #374 required. The post-merge review found the shared
  check matches names, so the real fail/null/chainer backends pass; #374
  stays open (item 2).
- **#372** merged as PR #379 (`6c07ebc`). Option (b) chosen: non-mobile
  calendar/profile/race routes now fetch `limit + 1` and return `413
  collection_too_large` instead of silently truncating past 100 objects;
  mobile cursor pagination is unchanged and no Android code was touched. A
  101-object regression test on the old code went red on all three routes.
- Also merged **PR #381** (not a queue item): `infra/azure/main.bicep`'s
  storage `networkAcls` now declares `ipRules: []` explicitly, so a redeploy
  clears stale IP rules instead of Azure preserving them (the #339 cleanup
  the owner had to do by hand on 2026-09-26). Static test only; no `az`
  command was run.
- **PR #382** merged at `e0a08be` (#170 item 6). `enableAccountWipe` (default
  false) grants the read identity the scope-wipe roles plus an ABAC-conditioned
  `blobs/write` on `…/__lock` blobs only. A delete-and-lease capability probe
  runs before any deletion, and the purge waits up to 65s for a held lease.
  Rollback must delete the four assignments explicitly (incremental deploys
  keep them). The Azure-side behaviour is unverified live.
- Post-merge verification of #379 found the calendar kind mismatch, now #384
  (item 1).

**Done since this list was last written (2026-09-18 → 09-19).**
- **#327** merged as PR #329 (`abaf224`) and **#330** as PR #332 (`d974819`).
  Both were `create`-only failures invisible to every pre-flight command.
- **#327** merged as PR #329 (`abaf224`). The storage `resourceAccessRules`
  block naming the Function App is gone, and `az deployment group validate` now
  returns `Succeeded` with 39 resources and no errors — run against the real
  subscription by the owner's session.
- **#320** merged as PR #325 (`56d3f8f`) and **#321** as PR #326 (`285ff03`).
  The admin plane now preserves kill-switch and contention 503s all the way out
  to the operator CLI, and durable writer rows no longer carry `credential_id`.
- **The GHCR digest is verified end to end.** It pulls on Container Apps
  anonymously (tested 2026-09-19 with a throwaway environment, since deleted),
  the package is public by inheritance from this repo, and the buildx provenance
  index is fine as-is — no `provenance: false` change needed. `readImage` and
  `syncImage` are filled in the owner's untracked parameter file.

**Done earlier (2026-09-17 → 09-18).**
- **#316** merged as PR #318 (`f9d13ee`). `.github/workflows/cloud-publish.yml`
  builds `Dockerfile.cloud` for `linux/amd64` on pushes to `main`, publishes to
  GHCR, signs the digest with keyless cosign and verifies it in the same run.
  The first run produced
  `ghcr.io/poopaskoopa/wattracker-cloud@sha256:8f81259c8a468650944e0dde9464b8a6b439b61cfb272869c44f231369057e96`,
  which fills **both** `readImage` and `syncImage`. Two owner steps remain
  before a deploy can pin it: flip the GHCR package to Public (it is private on
  first push and the workflow cannot change that), and confirm the digest
  actually pulls on Container Apps — buildx's default provenance makes it an
  index digest.
- **#169** is implemented in PR #319 (`wattracker/cloud/admin.py`). #320 and
  #321 were filed from its review, which is why they are items 1 and 2.

**Done earlier (2026-09-15 → 09-17).**
- **#305** merged as PR #313 (`89da4f3`) and **#307** as PR #314 (`30761c7`).
  Both were written by codex on 2026-09-15 and pushed to `agent2/*` **without
  a PR ever being opened**, so the queue looked untouched while the work sat
  finished on a branch. Open the PR, or say the branch is ready. #313 carried
  two review fixes on top: the shutdown `Retry-After` went 30 → 300 to match
  the iOS client's own backoff ceiling, and both 503 bodies collapsed to one
  neutral string so an anonymous caller cannot tell a deliberate shutdown from
  a failing security backend.
- **A registry push-and-sign workflow does not exist.** `cloud.yml:188` builds
  with `--load` and stops; nothing in `.github/workflows/` mentions `ghcr` or
  `cosign`. `readImage`/`syncImage` in `main.bicepparam` want signed immutable
  digests, so this is on the deployment critical path and is **not** blocked on
  a subscription. **Now filed as #316 and it is item 1.**

**Done earlier (2026-09-14 → 09-15).**
- **#298** merged as PR #308 (`38322dd`). The production race is fixed: an
  explicit backend selection is authoritative, and `refresh()` drops a write
  whose generation or backend changed under it. Verified over three review
  rounds; the first two revisions were refuted. Residuals are **#307**.
- **#300** merged as PR #306 (`f830fd9`): the docs describe hosted Windows CI,
  the self-hosted material is kept under `Historical:` headings, and the stale
  comments in `packaging/` and `tests/` are corrected.
- **#303** (`5fa6368`) rewrote this queue. **#277** was closed: items 3-9
  landed in #283 (`42966db`) and #291 in #297 (`72ac394`).
- **#305** was filed from the #304 review: the kill switch's 404 is
  indistinguishable from revocation, so a budget shutdown would unpair every
  phone.

Older history is in `git log` and on the issues.

**Pairing is wired on `main`.** `CloudClient.pair(code:)` →
`SessionGate.pair(code:label:)` → `PairingScreen`.

**The iOS app can be run against a real server on a device.**
`scripts/walking_skeleton_server.py --lan` enrols a writer, publishes a full
snapshot, mints pairing codes and writes the Mac's LAN address to
`ios/WatTracker/Config/Local.xcconfig`. `docs/ios-device-validation.md` is the
checklist and carries the traps — a 900-second code, and remints that wipe the
in-memory store along with the revoked-device record.

**The Android epic (#192-#199, plus #259 and #260) is taksmon's** by GitHub
assignee and is not on this queue.

**One iOS issue at a time.** `project.pbxproj` conflicts on almost every
concurrent edit — see `docs/agent-workflow.md` §4. This is why #258 waited for
#256 rather than running alongside it.

### Review findings — picked by label, when the owner asks

The December 2026 review is filed as labelled issues under #594. They are not
part of the numbered queue. Take one only when the owner asks for it, by number
or by label ("the next `security` issue", "all `sev:high` `area:cloud`").

- **Type:** `security`, `bug`, `performance`. **Severity:** `sev:critical`,
  `sev:high`, `sev:medium`, `sev:low`. **Area:** `area:cloud`, `area:local`,
  `area:ios`, `area:android`, `area:ci`.
- "The next one" means the highest severity that is open, marked `ready` and has
  no open PR; oldest first on a tie. `area:android` issues are taksmon's.
- For `security`, check the draft advisories too, because they cannot carry
  labels: `gh api 'repos/{owner}/{repo}/security-advisories?state=draft'`.
- **This repo is public. Never describe an exploitable, unfixed weakness in an
  issue, PR, commit message or branch name.** File it as a draft security
  advisory instead, and keep the fix PR's wording neutral until it is released.

### Before starting any iOS issue that already has a PR

Diff the existing PR's files against `main` **two-dot** (`git diff
origin/main <ref>`), not three-dot. A three-dot diff measures from the merge
base, so on a stale branch it presents already-merged work as new. PR #235 was
opened carrying an `api.py` change and 83 test lines that had merged three and
a half hours earlier as PR #237 (`9e1b3d2`); a two-dot diff against `main` is
empty for those files and would have caught it immediately.

PR #235 also re-implements the actor-reentrancy fix that PR #228 already
contains, under a different name — `sessionGeneration` against #228's
`lifecycleGeneration`, each with its own `refreshTaskID`. The two conflict on
`CloudSession.swift` and it is not a rebase conflict: whichever lands second
must drop its own counter and adopt the other's, then re-verify its reads.
Keep #228's, which was reviewed line by line. Two generation counters guarding
one actor is not a merge, it is a bug.

Both PRs are now closed — #253 and #254 re-applied that work onto `main`
instead. The two-dot rule above is the part to carry forward; the #235/#228
collision is kept as the worked example of why it matters.

### Say whether you ran it on a device

This section used to explain why #162 and #163 were held back: nothing in the
app target called `CloudSession.pair(code:)`, so the keychain was never
written and every screen rendered its empty state on a device. **That gap is
closed** — pairing is wired on `main` (`CloudClient.pair` → `SessionGate.pair`
→ `PairingScreen`) and #234 landed the harness to pair against.

The rule that outlived it: a screen that passes CI has not been shown to work.
Green `ios-tests` cannot see an unreachable screen, and it could not see the
sideways QR preview a device run caught on 2026-09-06. **If you build a
screen, say plainly whether you ran it on a device or only in CI.** That
disclosure is what lets the review catch what the tests cannot — and it is why
#161, #162 and #247 stay open after their code has merged.

### When an issue's premise has gone stale

Issue bodies are written at a point in time and `main` moves. #217 says the
`containerized` job is `parked at if: ${{ false }}` and that
`Dockerfile.cloud` "has never been built anywhere" — both were true when it
was filed and neither is true now: that job runs on `ubuntu-latest` on every
PR and already builds the image and verifies the `cloud` extra imports inside
it. #102 argues at length against an APIM cost that #213 removed from
`main.bicep` entirely.

So: **check the claims an issue rests on before implementing against them.**
When one has gone stale, say so in the PR description and scope to what is
actually left. Do not silently redo work that has landed, and do not invent
replacement scope to fill the gap — a smaller PR that says why it is smaller
is the right outcome.

### Finishing an item

- Report **"ready to merge"** and stop. Only the integrator merges, and only
  the integrator pushes to `main`.
- Say plainly what you could not verify. "Simulator execution unavailable in
  this environment" on #228 was the right disclosure and it is what let the
  review catch that the screen is unreachable on a device.
- If the PR does not close its issue, say so in the description and why —
  #219 did this correctly against #217.
- Do not start the next item while your PR is unreviewed *if* the next item
  touches the same files. Otherwise carry on; note the dependency in the PR.
- Answer for all four components at the end of the PR body: `Desktop:`,
  `Cloud:`, `iOS:` and `Android:`, each `this PR`, `#N` or `n/a <reason>`
  (`docs/mobile-parity.md`; the `android-line` check enforces it).
  - File the follow-up issues those lines reference before the merge, not after.
  - iOS and cloud issues join the work queue through the integrator. Do not
    queue them yourself.
  - Android issues are assigned to taksmon, and we post notes only: on the
    specific existing screen issue where there is one, never on the epic.
  - Reviewers challenge each `n/a`. The check proves only that a reason exists.
- iOS app changes ship to TestFlight automatically on merge to `main`
  (`docs/ios-testflight.md`), so do not bump versions or push `ios-v*` tags by
  hand.

## Scope

- Partition by feature, not by file. Cross-branch edits to shared modules
  (`db.py`, `server.py`) are fine — git merges them; simultaneous edits to one
  tree are not.
