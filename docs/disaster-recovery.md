# Disaster recovery and new-user setup

Start here if a computer, phone or the cloud is gone, or if you are setting
WatTracker up for the first time.

| What happened | Do this |
|---|---|
| New or wiped computer | [1. Desktop](#1-desktop-app-and-your-data), then [4. Connect](#4-connect-a-desktop-to-the-cloud), then [5. Phone](#5-phone) |
| Lost, new or wiped phone | [5. Phone](#5-phone) only |
| Cloud apps broken, storage intact | [3A](#3a-redeploy-storage-intact) |
| Cloud deleted, or its storage lost | [3B](#3b-rebuild-from-nothing), then 4, then 5 |
| Cloud answers 503 `public API unavailable` | [The kill switch](#kill-switch) |
| First-time rider on someone else's cloud | 1, then ask the cloud's owner for an invitation, then 4 and 5 |

**The desktop database is the source of truth.** The cloud holds a copy of it
for phones. Lose the cloud and nothing is lost for good. Lose the desktop
database with no backup and the training history is gone: nothing here
restores a desktop from the cloud.

**Not rehearsed end to end.** The restore steps were run on macOS. The cloud
steps come from the code and the original deployment notes; nobody has yet
rebuilt the cloud by following this page. Paste commands one line at a time
(a line ending in `\` continues on the next), and stop if one fails.
`read -rs` shows nothing while it waits: paste the value and press Return.

## 0. Save these now

Automatic backups are written to the **same disk** as the live database. They
do not survive losing the computer. Keep copies somewhere else.

| Save | Where it is | If you lose it |
|---|---|---|
| Data folder | `~/.wattracker/` (Windows: `%USERPROFILE%\.wattracker\`), unless `WATTRACKER_DATA_DIR` or `WATTRACKER_DB` is set | All training history |
| Deployment parameters (cloud owner) | `infra/azure/main.local.bicepparam`, untracked | Fill in the template again |
| `WATTRACKER_CLOUD_SERVER_SECRET` (cloud owner) | Password manager | Generate a new one |
| `WATTRACKER_OPERATOR_TOKEN` (cloud owner) | Password manager | Generate a new one and redeploy |
| `WATTRACKER_BUDGET_HOOK_TOKEN` (cloud owner) | Password manager | Set a new one on the Function App |
| Azure subscription ID, resource group, read app address, Function App name, both storage account names (cloud owner) | Password manager, as a note | Look them up in the Azure portal |
| Azure, GitHub, Apple and Google Play sign-ins, with 2FA recovery codes (cloud owner) | Password manager | You cannot redeploy or ship apps |

To copy the data folder, click **Settings > Backups > Back up now**, **quit
WatTracker** (and run `./stop.sh` if you started it with `./start.sh`), then copy it.
On macOS, with your own encrypted drive as the destination:

```sh
ditto ~/.wattracker "/Volumes/BACKUP/wattracker-$(date +%Y%m%d)"
```

**Time Machine also covers this**, as long as it backs up to another disk and
does not exclude the folder. `tmutil isexcluded ~/.wattracker` should answer
`[Included]`. It does not replace the password manager for cloud secrets.

The copy holds health data and may hold API keys. Store it encrypted, and
never put it in this repository.

The Keychain / Credential Manager is **not** in that copy. It holds the Zwift
password and the cloud credential. Both are replaced during recovery.

## 1. Desktop app and your data

### Install

| Platform | Get it |
|---|---|
| macOS (Apple silicon) | [`preview-latest`](https://github.com/poopaskoopa/wattracker/releases/tag/preview-latest), file ending `-macos.dmg`; or build it |
| macOS (Intel) | Build it, as below |
| Windows | Same release, file ending `-windows-setup.exe` |
| Linux | Build it: see [quickstart](quickstart.md) |

> **Restoring data? Check the build first.** You need one that includes
> [#541](https://github.com/poopaskoopa/wattracker/pull/541) and
> [#542](https://github.com/poopaskoopa/wattracker/pull/542). The
> `preview-latest` of 2026-10-24 has neither. Once both are merged, use a
> newer preview or build from `main`.

The published builds are unsigned. On macOS, check the file against the
release's `SHA256SUMS.txt`, drag the app to Applications, then run
`xattr -dr com.apple.quarantine /Applications/wattracker.app`. The file ending
`-connector.exe` is not the desktop app.

To build it on macOS (Python 3.12+), which avoids the quarantine step:

```sh
git clone https://github.com/poopaskoopa/wattracker.git
cd wattracker
packaging/build-macos.sh
```

This writes `release/wattracker-macos-<arch>.dmg`.

Use a build at least as new as the one that wrote your data. An older app
refuses to open a newer database.

### Start fresh, or restore

**Start fresh:** open the app and register an account. Done.

**Restore the whole data folder** (preferred). Do this before first opening
the app. If you already opened it, quit it (and run `./stop.sh` if you used
`./start.sh`). These commands move any new folder aside first:

```sh
[ -e ~/.wattracker ] && mv ~/.wattracker ~/.wattracker.before-restore-$(date +%Y%m%d%H%M%S)
ditto "/Volumes/BACKUP/wattracker-YYYYMMDD" ~/.wattracker
```

**Restore from Time Machine.** The folder is hidden, so Finder does not show it
by default:

1. Quit the app (and run `./stop.sh` if you used `./start.sh`).
2. In Finder, press **Command-Shift-G**, enter `~/.wattracker`, and press
   Return. If the folder does not exist, go to `~` and press
   **Command-Shift-Period** to show hidden files.
3. Click the Time Machine icon in the menu bar and choose **Browse Time
   Machine Backups**. If the icon is missing, open Time Machine from
   Applications.
4. Go back to the date you want. For a new or wiped computer, select the whole
   `.wattracker` folder. For an earlier day, select one file in `backups/`.
5. Click **Restore**. If you restored one backup file, continue below from
   "List the backups".

**Restore from one backup file.** Use this if you only have a
`wattracker-YYYYMMDD-HHMMSS-<reason>.db` file, or want an earlier day. Quit
the app (and run `./stop.sh` if you used `./start.sh`). **Copy** the file in,
without renaming it, and keep the original elsewhere:

```sh
mkdir -p ~/.wattracker/backups
cp "/Volumes/BACKUP/wattracker-YYYYMMDD-HHMMSS-daily.db" ~/.wattracker/backups/
```

Without #542, restoring an old backup into a full `backups/` folder can delete
that backup instead of restoring it.

List the backups with the macOS app:

```sh
/Applications/wattracker.app/Contents/MacOS/wattracker restore
```

Then restore one, replacing `1` with the number shown:

```sh
/Applications/wattracker.app/Contents/MacOS/wattracker restore --restore 1
```

From a source checkout, use `.venv/bin/python -m wattracker.restore_backup`
in place of `/Applications/.../wattracker restore`.

On Windows, run `wattracker-restore.exe` and then
`wattracker-restore.exe --restore N` from the install folder. The tool first
saves any database it is about to replace.

If it refuses because the `pre-restore backup failed`, the current database is
probably damaged. Move it aside, list the backups again because the numbers
can change, then restore:

```sh
d=~/.wattracker/damaged-$(date +%Y%m%d%H%M%S)
mkdir "$d" && mv ~/.wattracker/wattracker.db* "$d"/
```

Ignore any new `pre-restore` entry of 0 B.

### Check

- [ ] Your old username and password sign in.
- [ ] Activities shows your latest ride.
- [ ] Settings: re-enter the Zwift password, and check the Activities folder.
- [ ] Settings > Cloud sync says **Not enrolled** on a new computer. That is
      expected. Continue with [step 4](#4-connect-a-desktop-to-the-cloud).

## 2. Who can use the cloud

**Only people the owner invites.** The apps and this repository are public,
and the cloud address can be extracted from the phone apps, but none of them
contains a credential.

```
owner's operator token -> invitation -> one desktop user -> pairing code -> phone
                          15 min, once                      10 min, once
```

| Step | Who can do it | What it grants |
|---|---|---|
| Create an invitation | Holder of the operator token | One enrollment |
| Enroll a desktop | Holder of an unused invitation | Its own isolated storage area. The desktop then signs every request with a key kept in its OS keychain. |
| Pair a phone | An enrolled desktop | Read access to that rider's data only. The phone can also see and revoke that rider's other phones. The desktop can also allow RPE edits. |

A rider cannot invite others. A rider **can** pair any number of devices,
including a friend's; those see that rider's data and count against that
rider's quota. Without an invitation or a pairing code, every data request is
refused.

### Owner commands

Run these from a source checkout set up as in the
[quickstart](quickstart.md#running-from-source):

```sh
export WATTRACKER_CLOUD_READ_ENDPOINT='https://READ_APP_HOST'
read -rs WATTRACKER_CLOUD_OPERATOR_TOKEN && export WATTRACKER_CLOUD_OPERATOR_TOKEN

.venv/bin/python -m wattracker.cloud.admin invite
.venv/bin/python -m wattracker.cloud.admin list-installations
.venv/bin/python -m wattracker.cloud.admin revoke-installation HANDLE
.venv/bin/python -m wattracker.cloud.admin version
```

- The deployment calls this same value `WATTRACKER_OPERATOR_TOKEN`; these
  commands read `WATTRACKER_CLOUD_OPERATOR_TOKEN`.
- The first call after a quiet period can time out while the app starts. Try
  again once.
- The list shows no names. Run it before and after each enrollment, and write
  down whose handle is whose.
- Revoking cuts off that desktop and all its phones. It does not delete their
  cloud data, and a revoked desktop can no longer delete it either.
- **If the operator token leaks,** replace it: someone holding it can enroll
  themselves and revoke everyone. Follow [3A](#3a-redeploy-storage-intact)
  with a new token, wait 15 minutes for any stolen invitation to expire, then
  revoke every handle you do not recognise. The list shows at most 64 rows,
  revoked ones included.

### What invitations do not stop

Strangers cannot read or store data, but anyone who knows the address can send
requests that wake the containers and cost compute time. Each app is limited
to one small replica. The $10 budget is an alarm, not a hard cap: at 80% it
stops writes and at 100% the API answers 503, but billing data arrives late
and refused requests still use compute.

## 3. Cloud

Owner only. [infra/azure/DEPLOY.md](../infra/azure/DEPLOY.md) has the full
detail behind each step.

You need:

- a source checkout with its `.venv`, set up as in the
  [quickstart](quickstart.md#running-from-source);
- the Azure CLI with Bicep, Azure Functions Core Tools 4, cosign and ripgrep;
- the GitHub CLI, signed in. `deploy_cloud.py` accepts only the Apple silicon
  Homebrew copy at `/opt/homebrew/bin/gh`;
- the items from [section 0](#0-save-these-now).

### 3A. Redeploy, storage intact

Enrollments and pairings live in the storage account, so they survive this.
From a clean checkout of current `main`, with `main.local.bicepparam` in
`infra/azure/`:

```sh
az login
az account set --subscription 'YOUR_SUBSCRIPTION_ID'
export RESOURCE_GROUP='YOUR_RESOURCE_GROUP'
export WATTRACKER_CLOUD_READ_ENDPOINT='https://READ_APP_HOST'
read -rs WATTRACKER_CLOUD_SERVER_SECRET && export WATTRACKER_CLOUD_SERVER_SECRET
read -rs WATTRACKER_OPERATOR_TOKEN && export WATTRACKER_OPERATOR_TOKEN
export WATTRACKER_CLOUD_OPERATOR_TOKEN="$WATTRACKER_OPERATOR_TOKEN"

.venv/bin/python scripts/deploy_cloud.py infra/azure/main.local.bicepparam \
  --resource-group "$RESOURCE_GROUP" --always-deploy
```

Paste each saved secret at its silent prompt. To replace one, paste the output
of the matching `openssl` command in 3B.

**When you replace the operator token,** the script can end with `cloud admin
version command failed`, because the running apps still hold the old one.
Restart the active revision of both container apps in the Azure portal, then
run `admin version` yourself. Also check that `readImage` and `syncImage` in
the parameter file still match what is deployed: a failed run puts the old
values back.

If the container apps **environment** was recreated, the address may have
changed. Go to [3C](#3c-if-the-cloud-address-changed).

### 3B. Rebuild from nothing

If only the storage account was lost, do the same steps but create only what is
missing. **If `wattracker-vnet` still exists, do not run `az network vnet
create`:** it can remove the live network's subnets. Still run the `export`,
`az login` and `az account set` lines from DEPLOY.md section 1, with your
existing names, because later steps use them.

Every enrollment and pairing is gone. Each desktop needs a new invitation and
each phone a new pairing.

1. **Secrets.** Generate them, and save them in a password manager before
   going on:

   | Secret | Command |
   |---|---|
   | `WATTRACKER_CLOUD_SERVER_SECRET` | `openssl rand -base64 32` |
   | `WATTRACKER_OPERATOR_TOKEN` | `openssl rand -hex 32` |
   | `WATTRACKER_BUDGET_HOOK_TOKEN` | `openssl rand -hex 32` |

   Export all three with `read -rs` as in 3A, then run
   `export WATTRACKER_CLOUD_OPERATOR_TOKEN="$WATTRACKER_OPERATOR_TOKEN"`.
   Use the same terminal for every step below.
2. **Resource group, network and budget Function App.** Follow
   [DEPLOY.md section 1](../infra/azure/DEPLOY.md#1-bootstrap-or-recreate-the-flex-function-app-unverified-commands).
   Skip its `az functionapp delete` line. Note the Function's name, host and
   principal ID.
3. **Parameters.** Restore `main.local.bicepparam`, or copy
   `main.bicepparam` to that name and replace every `TODO_`. Even in a
   restored file, update `budgetHookHost`, `budgetHookFunctionAppName`,
   `budgetHookPrincipalId`, `budgetStartDate` and `budgetEndDate`.
4. **Image.** Get the current digest and verify it, using
   [Immutable cloud image handoff](../infra/azure/DEPLOY.md#immutable-cloud-image-handoff).
   Put the same reference in `readImage` and `syncImage`.
5. **Deploy.** Use `az` directly this time. `deploy_cloud.py` expects a cloud
   that already answers. Read the `what-if` output before running `create`.

   ```sh
   cd infra/azure
   az deployment group validate --resource-group "$RESOURCE_GROUP" --parameters main.local.bicepparam
   az deployment group what-if  --resource-group "$RESOURCE_GROUP" --parameters main.local.bicepparam
   az deployment group create   --resource-group "$RESOURCE_GROUP" --parameters main.local.bicepparam
   cd ../..
   ```

   `create` can still fail after the first two pass.
6. **Budget hook.** Until this works, the budget cannot shut anything down.
   From a clean checkout of `main`, before any rider enrolls:

   ```sh
   .venv/bin/python scripts/migrate_budget_hook.py \
     --resource-group "$RESOURCE_GROUP" --subscription "$SUBSCRIPTION_ID" \
     --function-app-name "$FUNCTION_APP_NAME" \
     --bootstrap-storage-name "$BOOTSTRAP_STORAGE_NAME" \
     --params infra/azure/main.local.bicepparam --from-step 3
   ```

   It publishes the hook, then turns the public API off and on again to prove
   the switch works. Add `--dry-run` to see the commands first.
7. **Read the new address:**

   ```sh
   export WATTRACKER_CLOUD_READ_ENDPOINT="https://$(az containerapp show --name wattracker-read \
     --resource-group "$RESOURCE_GROUP" --query properties.configuration.ingress.fqdn --output tsv)"
   ```

8. **Check.** `admin version` prints a commit, and `admin list-installations`
   prints `{"installations": []}`.
9. Continue with [3C](#3c-if-the-cloud-address-changed).

### 3C. If the cloud address changed

The phone apps have the address built in, so pairing again is not enough.
Compare the new address with the one you had. If it differs:

1. Set the new host, without `https://`, in both release environments. Each
   command prompts for the value:

   ```sh
   gh secret set WATTRACKER_IOS_API_HOST --env ios-code-signing
   gh secret set WATTRACKER_ANDROID_CLOUD_AUTHORITY --env android-code-signing
   ```

2. Ship new builds: [rebuilding the phone apps](#rebuilding-the-phone-apps).
3. Give every desktop a new invitation (step 4), and pair every phone again
   with the new build (step 5).

### Kill switch

It does not reset itself, even in a new month. While it is on, `invite`,
`list-installations` and `revoke-installation` fail with misleading errors.
Find out what spent the money first, then clear it:

```sh
az login
az account set --subscription 'YOUR_SUBSCRIPTION_ID'
export RESOURCE_GROUP='YOUR_RESOURCE_GROUP'
export FUNCTION_APP_NAME='YOUR_FUNCTION_APP'
read -rs WATTRACKER_BUDGET_HOOK_TOKEN
FUNCTION_HOST="$(az functionapp show --name "$FUNCTION_APP_NAME" \
  --resource-group "$RESOURCE_GROUP" --query properties.defaultHostName --output tsv)"
FUNCTION_HOST_KEY="$(az functionapp keys list --name "$FUNCTION_APP_NAME" \
  --resource-group "$RESOURCE_GROUP" --query functionKeys.default --output tsv)"
curl --fail-with-body --request POST "https://$FUNCTION_HOST/budget/clear" \
  --header "x-functions-key: $FUNCTION_HOST_KEY" \
  --header "X-Wattracker-Budget-Token: $WATTRACKER_BUDGET_HOOK_TOKEN"
```

The same 503 appears when the apps cannot read their storage. If it continues
a few minutes after a successful clear, check the storage account and its
permissions, then try [3A](#3a-redeploy-storage-intact).

## 4. Connect a desktop to the cloud

1. **Owner:** run `admin invite` and send the rider the invitation and the
   read endpoint privately. The invitation works once, for 15 minutes.
2. **Rider:** in **Settings > Cloud sync**, fill in **Cloud read endpoint** and
   **Enrollment invitation**, tick **Enable cloud sync**, and click **Save
   cloud settings**.
3. Wait for **Last successful push** to show a time. Sync runs every 15
   minutes.

**Enrolling again disconnects every phone paired before.** Pair each one again
([step 5](#5-phone)).

If you run from source, install with `pip install -e '.[desktop,ble]'` as in the
quickstart. `./start.sh` alone does not install what enrolling needs.

Each WatTracker account on the computer needs its own invitation. The
computer's clock must be correct to within five minutes.

**After restoring an older database, always enroll again,** even if Settings
says **Enrolled**. Otherwise the cloud can reject every upload with
`stale revision`.

**Restored database?** Use a build that includes
[#541](https://github.com/poopaskoopa/wattracker/pull/541). Without it,
enrolling again reports success but uploads almost nothing.

If the app quits while enrolling, or Settings then says `Cloud sync endpoint is
not configured`, enroll again with a new invitation.

**Owner, afterwards:** enrolling again creates a new installation and does not
remove the old one. Revoke the old handle. That does not delete
the old installation's cloud data, and there is no command that does.

## 5. Phone

Nothing on the phone needs backing up. Pairing connects it to whichever
rider's desktop made the code, so there is no user ID to re-enter.

1. **Install.**
   - **iOS:** install TestFlight, sign in with the invited Apple account, and
     install WatTracker. The owner adds testers in App Store Connect.
     TestFlight builds expire after 90 days.
   - **Android:** install from Google Play with the opt-in link for
     internal testing; the owner adds testers in Play Console. As of
     2026-12-23 no release has been published this way (#199), so the owner
     must first cut one, below.
2. **On the desktop:** **Settings > Cloud sync > Generate pairing code**.
3. **On the phone:** choose the cloud data source, then scan the QR code or
   type the code. It works once, for 10 minutes.
4. **Check** that the phone shows your latest ride.
5. **Remove the old phone:** on the desktop, **Refresh paired devices**, then
   **Revoke**. Do this straight away for a lost or stolen phone; it works even
   with sync turned off.

To let the phone set RPE, tick **Allow this device to edit rides** beside it.

### Rebuilding the phone apps

Owner only.

- **iOS:** tag the tip of `main` with a version above the newest TestFlight
  build: `git tag ios-vX.Y.Z && git push origin ios-vX.Y.Z`, then approve the run
  in GitHub Actions. If the signing
  certificate is lost or expired, follow
  [ios-testflight.md](ios-testflight.md#the-one-time-manual-setup-in-order).
- **Android:** tag a commit on `main`:
  `git tag android/vX.Y.Z && git push origin android/vX.Y.Z`, then approve the
  run. If the upload key is lost, follow
  [android-distribution.md](android-distribution.md).

## Finished?

- [ ] The desktop shows your latest ride.
- [ ] **Last successful push** is recent.
- [ ] The phone shows the same ride.
- [ ] `admin list-installations` shows only handles you recognise as active.
- [ ] A new copy of the data folder is stored off this computer.
