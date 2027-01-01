# Disaster recovery and new-user setup

Start here if a computer, phone or the cloud is gone, or if you are setting
WatTracker up for the first time.

| What happened | Do this |
|---|---|
| New or wiped computer (if lost or stolen, [cut the old one off](#lost-or-stolen-phone) first) | [1. Desktop](#1-desktop-app-and-your-data), then [4. Connect](#4-connect-a-desktop-to-the-cloud), then [5. Phone](#5-phone) |
| **Phone lost or stolen** | [Cut it off now](#lost-or-stolen-phone), then [5. Phone](#5-phone) for the new one |
| New or wiped phone, old one accounted for | [5. Phone](#5-phone) only |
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
| **Which installation handle is whose** (cloud owner) | Nowhere, until you [write it down](#which-handle-is-whose) | You cannot safely cut off one lost phone or computer |
| Azure, GitHub, Apple and Google Play sign-ins, with 2FA recovery codes (cloud owner) | Password manager | You cannot redeploy or ship apps |

**Cloud owner: write down whose handle is whose now, before anything is lost.**
The cloud does not record it, and you cannot reliably work it out later. See
[Which handle is whose](#which-handle-is-whose).

To copy the data folder, click **Settings > Backups > Back up now**, **quit
WatTracker** (and run `./stop.sh` if you started it with `./start.sh`), then copy it.
On macOS, with your own encrypted drive as the destination:

```sh
ditto ~/.wattracker "/Volumes/BACKUP/wattracker-$(date +%Y%m%d)"
```

On Windows, see [the PowerShell commands](#windows-commands).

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
> [#542](https://github.com/poopaskoopa/wattracker/pull/542); each page must
> say **Merged**. Ignore the date on the release page: it does not change when
> the files do. Copy the commit after "built from main commit" there, open
> `https://github.com/poopaskoopa/wattracker/commits/COMMIT`, and look for
> `#541` and `#542` in the list. If they are not on the first page, click
> **Older** and keep looking until you pass the date each one was merged. If
> either is missing or you are unsure, build from `main` as below.

The published builds are unsigned. On macOS, download both
`desktop-preview-…-macos.dmg` and `desktop-preview-…-SHA256SUMS.txt`, then check
the download. It must say `OK`:

```sh
cd ~/Downloads
shasum -a 256 --ignore-missing -c desktop-preview-*-SHA256SUMS.txt
```

Open the `.dmg`, drag the app to Applications, then run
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

**Before you move, delete or restore any WatTracker data, stop WatTracker:** quit
the app, run `./stop.sh` if you used `./start.sh`, and close anything else that has
the database open. A program that still has the old database open can damage the
restored one, and the restore cannot always detect it.

**Restore the whole data folder** (preferred). Do this before first opening
the app. If you already opened it, stop it as above. These commands move any new
folder aside first:

```sh
[ -e ~/.wattracker ] && mv ~/.wattracker ~/.wattracker.before-restore-$(date +%Y%m%d%H%M%S)
ditto "/Volumes/BACKUP/wattracker-YYYYMMDD" ~/.wattracker
```

**Restore from Time Machine onto a new or wiped Mac.** Not tested. Connect the
backup disk first.

- **Simplest:** open **Migration Assistant** (in Applications > Utilities, or
  offered when you first set up the Mac), choose **From a Mac, Time Machine
  backup or Startup disk**, and transfer your old user account. Log in to that
  account and check that `~/.wattracker` is there. See
  [Apple's steps](https://support.apple.com/en-us/102551).
- **Only this folder:** follow the steps below, but in step 3 hold **Option**
  while the Time Machine menu is open, choose **Browse Other Backup Disks**, and
  pick the old Mac. If you are asked where to restore, choose your home folder.

If macOS says `.wattracker` already exists, cancel, move the existing one aside
with the first command above, and restore again.

**Restore from Time Machine on the same Mac.** The folder is hidden, so Finder
does not show it by default:

1. Quit the app (and run `./stop.sh` if you used `./start.sh`).
2. In Finder, press **Command-Shift-G**, enter `~/.wattracker`, and press
   Return. If the folder does not exist, go to `~` and press
   **Command-Shift-Period** to show hidden files.
3. Click the Time Machine icon in the menu bar and choose **Browse Time
   Machine Backups**. If the icon is missing, open Time Machine from
   Applications.
4. Go back to the date you want. To get everything back, select the whole
   `.wattracker` folder. For an earlier day, select one file in `backups/`.
5. Click **Restore**. If you restored one backup file, continue below from
   "Check your build first".

**Restore from one backup file.** Use this if you only have a
`wattracker-YYYYMMDD-HHMMSS-<reason>.db` file, or want an earlier day. Quit
the app (and run `./stop.sh` if you used `./start.sh`). **Copy** the file in,
without renaming it, and keep the original elsewhere:

```sh
mkdir -p ~/.wattracker/backups
cp "/Volumes/BACKUP/wattracker-YYYYMMDD-HHMMSS-daily.db" ~/.wattracker/backups/
```

**Check your build first,** [as above](#install): it must include #542. Without it,
a restore can delete the backup you chose, or lose data if WatTracker is open. Quit
WatTracker fully, and do not reopen it until the restore finishes.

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

The tool first saves any database it is about to replace.

**If it says `the database is in use by another program`,** nothing is damaged: do
not move any files. Quit WatTracker, run `./stop.sh` if you used `./start.sh`,
close anything else that has the database open, and try again. `Refusing to restore:
a wattracker process is running` or `something is listening on port` means the same.

**If it says `backup ... is not usable`,** the backup you chose could not be copied, or
is damaged. The current database was not changed, so do not move it. Check the free space
and your access to the data folder, then list the backups and choose another one.

**If it says `pre-restore backup failed`,** read the rest of the line:

- `database or disk is full`: free some space (about three times the size of the
  database) and try again.
- `Permission denied` or `disk I/O error`: fix access to the data folder, or check
  the disk, and try again.
- `malformed` or `not a database`: the current database is damaged.
  [Move it aside](#move-the-database-aside), then restore.

**If it says `different page size`,** [move the current database
aside](#move-the-database-aside), then restore.

**If it says `the final check failed` or `may or may not have taken effect`,** do not
open WatTracker. The previous database is saved as the `pre-restore` backup it names.
Check the disk and free space, list the backups again because the numbers have
changed, then restore again.

**If it says `another program created a database during the restore`,** nothing was
restored, and the new database and your backups were left alone. Stop everything that
uses WatTracker's data. Then open WatTracker, look at what is in that database, and
quit it again. If you need nothing in it, run the restore again: it saves that
database as a `pre-restore` backup first. If you do need something in it, [move it
aside](#move-the-database-aside) and keep it, then restore.

**If it says `files that belong to one are still there`,** the database is missing but
its `-wal`, `-shm` or `-journal` file is not. That file may hold rides saved nowhere
else, so do not delete it. Nothing was changed. [Move the files
aside](#move-the-database-aside), keep them, then restore. (On Windows an empty `-wal`
can stay beside a database named by `WATTRACKER_DB` after you quit. That is normal, and
it alone does not stop a restore.)

**If it says `This step needs a drive that supports hard links`,** the data folder is
on a drive that cannot restore safely, such as FAT, exFAT or some network drives. No
database was created. Copy the **whole** data folder to this computer's main drive and
set `WATTRACKER_DATA_DIR` to the copy. If you use `WATTRACKER_DB`, set it to the
database's path inside the copy. Then restore again in the same terminal. Keep them
set every time you start WatTracker, or it opens the old folder.

#### Move the database aside

Only when a message above sends you here. **Stop WatTracker first,** as above. These
commands move `wattracker.db` **together** with any `wattracker.db-wal`, `-shm` and
`-journal` file to a new folder. Never move or delete just one of them, and keep the
folder: an empty `-wal` and a `-shm` can stay after WatTracker quits, and they belong
with the database. If you use `WATTRACKER_DATA_DIR` or `WATTRACKER_DB`, use that place instead of
`~/.wattracker`.

```sh
d=~/.wattracker/set-aside-$(date +%Y%m%d%H%M%S)
mkdir "$d" && mv ~/.wattracker/wattracker.db* "$d"/
```

Then list the backups again, because the numbers can change, and restore.

#### Windows commands

**Not tested on Windows.** Use PowerShell, with WatTracker quit and `E:` as your
backup drive.

Copy the data folder out:

```powershell
Copy-Item "$HOME\.wattracker" "E:\wattracker-$(Get-Date -Format yyyyMMdd)" -Recurse
```

Restore the whole folder, moving any new one aside first:

```powershell
if (Test-Path "$HOME\.wattracker") { Rename-Item "$HOME\.wattracker" ".wattracker.before-restore-$(Get-Date -Format yyyyMMddHHmmss)" }
Copy-Item "E:\wattracker-YYYYMMDD" "$HOME\.wattracker" -Recurse
```

Or copy in one backup file, list the backups, and restore one by its number:

```powershell
New-Item -ItemType Directory -Force "$HOME\.wattracker\backups"
Copy-Item "E:\wattracker-YYYYMMDD-HHMMSS-daily.db" "$HOME\.wattracker\backups"
& "$env:LOCALAPPDATA\Programs\wattracker\wattracker-restore.exe"
& "$env:LOCALAPPDATA\Programs\wattracker\wattracker-restore.exe" --restore 1
```

[Move the database aside](#move-the-database-aside), together with its `-wal`, `-shm`
and `-journal` files, only when a message sends you there:

```powershell
$d = "$HOME\.wattracker\set-aside-$(Get-Date -Format yyyyMMddHHmmss)"
New-Item -ItemType Directory $d
Move-Item "$HOME\.wattracker\wattracker.db*" $d
```

### Check

- [ ] Your old username and password sign in.
- [ ] Activities shows your latest ride.
- [ ] Settings: re-enter the Zwift password, and check the Activities folder.
- [ ] Settings > Cloud sync says **Not enrolled** on a new computer. That is
      expected. (After Migration Assistant it may say **Enrolled**; enroll again
      anyway.) Continue with [step 4](#4-connect-a-desktop-to-the-cloud).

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

.venv/bin/python -m wattracker.cloud.admin version
.venv/bin/python -m wattracker.cloud.admin list-installations
.venv/bin/python -m wattracker.cloud.admin revoke-installation HANDLE
```

**To invite someone,** always start with [check for room](#check-for-room-first). The
command is in [the steps after it](#write-each-handle-down).

- The deployment calls this same value `WATTRACKER_OPERATOR_TOKEN`; these
  commands read `WATTRACKER_CLOUD_OPERATOR_TOKEN`.
- The first call after a quiet period can time out while the app starts. Try
  again once.
- If the cloud accepts only Cloudflare, `READ_APP_HOST` is your custom domain
  everywhere in this guide, including the address you give riders. The Azure
  hostname answers `403`; restarting the apps does not fix that.
- Revoking cuts off that desktop and all its phones. It does not delete their
  cloud data, and a revoked desktop can no longer delete it either.
- Revoking cannot be undone.

### Which handle is whose

**The list shows at most 64 installations, and revoked ones count.** It has no
names or dates, gives no warning when it is cut short, and has no second page.
Count the rows first:

```sh
.venv/bin/python -m wattracker.cloud.admin list-installations | grep -o operator_handle | wc -l
```

- **64 rows: treat the list as incomplete.** The installation you want may be
  hidden, so never pick a handle from this list.
- **Fewer than 64:** the list is complete, but it still cannot tell you whose a
  handle is.
- **0 rows** usually means the command failed. Run it without the `| grep` part.
  Trust a zero only if it prints `{"installations": []}`.

#### Check for room first

**Do this before the first invitation, every time,** also when you replace a computer
or try a failed enrollment again.

1. Let every unused invitation expire (15 minutes).
2. Count every row, including revoked ones.
3. Add one for **every** new desktop account you expect to enroll, including
   replacements. Each WatTracker account on a computer counts.
4. **Go on only if the total is less than 64.** If it reaches 64, stop before sending
   any invitation.

| Rows now | You plan to enroll | Total | |
|---|---|---|---|
| 62 | 1 | 63 | Go on |
| 63 | 1 | 64 | **Stop** |
| 62 | 2 | 64 | **Stop**, also for the first one |

Revoking an installation leaves its row in the list, so it does not make room. With 63
rows you cannot identify even one more enrollment this way.

**If the command failed, or you are not sure of the count, stop.** Check the command's
full output before trusting a zero.

**If there is no room,** pause ordinary enrollment. Riders already connected are not
affected, and a handle in your notes can still be revoked. If a device is missing or the
operator token leaked, keep the public API off and
[contain it](#contain-a-missing-device). Do not guess, and do not delete anything just
to make room.

#### The three handle rules

Every step in this guide that records or revokes a handle follows these. A "rider" here
is one WatTracker account on one computer.

<a id="rule-1"></a>**Rule 1. An attempt is proven, or it proves nothing.** An attempt is
one click on **Save cloud settings** with an invitation in the box. A click with the box
empty is not an attempt. It is proven only if **all** of this is true:

- Right after that click, Settings came back with **no error message**. The message shows
  only once, so a page that did not load, or a rider who is not sure, means not proven.
- On that same page, **Last successful push** said `Never`, or a different time than
  before the click. If it said `Never`, a time appeared later.
- The owner's lists from before and after are complete (fewer than 64 rows), and
  **exactly one** handle is new. That handle is this rider's.

**Enrolled**, a pairing code or a recent push is not proof: an older enrollment can give
all three after a failed attempt.

<a id="rule-2"></a>**Rule 2. A rider's notes count only while their latest attempt is
proven.** After an unproven attempt they may be using the old handle or the new one. Leave
both alone, and do not use your notes for that rider. One exception: if the invitation has
expired and a complete list shows no new handle, that attempt changed nothing: ignore it.

<a id="rule-3"></a>**Rule 3. Revoke only these:**

- **A proven handle in your notes,** if Rule 2 lets you use them: one the rider has since
  replaced, the one a missing device used, or the one a computer you no longer use had.
  For a computer you no longer use, first wait until its replacement is proven, if it has
  one. The list does not have to show the handle. An unknown handle may go only under the
  next two points.
- **For a missing device, if Rule 2 lets you use its rider's notes, also every unknown
  handle from their attempts.** If other riders were enrolling at the same time, only once
  each of them has a later proven attempt. Until then, contain it.
- **Every `active` handle that is not the newest proven one of a rider you keep
  connected,** but only if the list has fewer than 64 rows and the latest attempt of
  **every** rider you keep connected is proven. A rider whose device is missing is not one
  of those: they are cut off too and must enroll again. For a missing computer, that is
  every account on it.

**In any other case do not guess.** If a device is missing or the operator token may have
leaked, [contain it](#contain-a-missing-device). If not, leave every handle alone: the
riders keep working.

#### Write each handle down

Do this for one rider at a time, and finish it before you invite the next.

1. [Check for room](#check-for-room-first). Go on only if there is.
2. List, and keep the full output:

   ```sh
   .venv/bin/python -m wattracker.cloud.admin list-installations
   ```

3. In your private notes, write the person, which computer, which WatTracker account on
   it, the date and "not proven". Keep every attempt, also the failed ones.
4. Create one invitation, and send it as in
   [section 4](#4-connect-a-desktop-to-the-cloud):

   ```sh
   .venv/bin/python -m wattracker.cloud.admin invite
   ```

5. **Do not wait for a push.** As soon as the rider makes the first report, list again and
   keep the full output. No report by the time the invitation expires? Ask. No answer counts
   as "not sure". Use the first line that fits:
   - **An error, "not sure", or Enrollment says Not enrolled:** use the table below now.
   - **Not exactly one new handle, or the same old time as before the click:** use the table
     below now.
   - **`Never`:** it cannot be proven yet. Note the new handle as "unknown" and send no new
     invitation. The second report comes within 30 minutes; if it does not, ask. A time
     appeared: go to step 6. Still `Never`, or no answer: use the table below.
   - **A different time than before the click:** go to step 6.
6. Proven by [Rule 1](#rule-1)? Replace "not proven", and any "unknown" note for that
   handle, with the new handle and the number of rows, and save this list: you cannot list
   while the cloud is off. Now [Rule 3](#rule-3) lets you revoke the handle it replaced, if
   there was one.

**Not proven?** Find what happened. For a line that says "Invitation expired", list again
after it has expired and use that list:

| What you see (use the first line that fits) | What to do |
|---|---|
| More new handles than the invitations you sent since the list in step 2 | Someone else can invite. Treat it as a [leaked operator token](#if-the-operator-token-leaks). |
| No error, **Enrolled**, one new handle, but still `Never` after 30 minutes | Send no new invitation yet. The rider checks **Status** and the internet connection. If **Status** says `Disabled`, tick **Enable cloud sync** and save, with the invitation box empty. `cloud sync failed (403)` or `(503)` can mean that the [budget](#kill-switch) paused uploads. Fix that and wait up to 30 minutes more: when a time appears, go back to step 6. If none does, or it cannot be fixed, use the lines below: the invitation has expired by then. Start again only once the cause is fixed, because every try can use another row. |
| An error, **Not enrolled**, the same old time, no new handle, or the rider is not sure, and the 15 minutes are not over | The rider may enter the **same** invitation again. After the same old time, first check that the invitation box is filled in and that the build includes [#541](https://github.com/poopaskoopa/wattracker/pull/541). That is a new attempt with a new first report: go back to step 5 and judge only that one, but still compare with the list from step 2. If it fails too, wait until the 15 minutes are over and use a line below. |
| Invitation expired, no new handle | Nothing changed. Start again at step 1. |
| Invitation expired, one new handle | Note it as "unknown" under this attempt. It may be this rider's, or a stranger's who used the invitation. If the old time had not changed, first make sure the build includes [#541](https://github.com/poopaskoopa/wattracker/pull/541). Then start again at step 1. |
| Two or more new handles, but no more than the invitations you sent | Note them all as "unknown" under every rider who was enrolling. Let every invitation expire, then start again at step 1, one rider at a time. |

An unknown handle counts as a row. If there is no room to start again, leave everything as
it is. Once an attempt is proven, Rule 3 says when the unknown handles can go.

**No notes yet?** If you have only ever invited one rider, the list has fewer than 64
rows, exactly one handle is `active` and their desktop can generate a new pairing code,
that handle is theirs. In any other case, one `active` handle proves nothing.
[Check for room](#check-for-room-first) for **all** the riders. If there is room, have
each [enroll again](#enrolling-again), one at a time, and pair every phone again. Once all
are proven, use Rule 3 to revoke the rest.

### After revoking, check it was the right one

**First make sure [Rule 3](#rule-3) allows it.** A rider who has enrolled again since
counts as one of the riders in step 2.

**Before you revoke,** if you can reach the affected rider, have them turn cloud
sync on and click **Generate pairing code**. They must get a code. If they do not,
the test in step 3 proves nothing.

In steps 2 and 3, ignore an older code still on the page and read the message:

- `A pairing code could not be generated right now`: the only one that counts as a
  failure.
- `Another cloud operation is still running`: the test did not run. Wait a minute
  and click again.
- `Cloud enrollment is not complete`: this desktop has no finished enrollment it can
  use, so the test proves nothing about the revoked handle.

If **Enrollment** says `Busy with another cloud operation. Reload this page in a minute.`,
do that before you trust anything on the page.

1. The command must print `"status": "revoked"` with the handle you meant. Check
   this for each handle.
2. **Every other rider:** first check that the API is on (the
   [kill switch check](#kill-switch) prints `404`). With **Enable cloud sync**
   ticked and saved, each clicks **Generate pairing code**. A new code with no
   error message means they are fine. On a failure, check their internet connection
   and that the computer's keychain is unlocked, and try again. If it still fails,
   treat them as wrongly revoked: the missing device **may still work**, so
   [contain it](#contain-a-missing-device) first. Later they need a new invitation, after
   you [check for room](#check-for-room-first), and must pair every phone again. (Their
   desktop still says **Enrolled**. Its status may show `Cloud RPE edit pull failed.`,
   or `cloud sync failed (401)` once there is something new to upload.)
3. **The affected rider,** only if their desktop has not enrolled again and they got
   a code just before you revoked: with sync still on, the internet working and the
   keychain unlocked, the same click must now show the failure message, and Settings
   must still say **Enrolled**. A greyed-out button proves nothing. If they still have
   another phone paired from the same installation, it must stop updating.
4. **If step 3 is not possible,** nothing can test it directly. Rely on it only if
   [Rule 3](#rule-3) allowed the revoke, step 2 passed, and you either knew the handle or
   revoked **every** handle that rider may have used, unknown ones included. Otherwise
   treat it as not cut off.

### Contain a missing device

Use this when a phone or computer is missing and you cannot tell which handle to
revoke. It stops the cloud for **everyone**: no phone can read, no desktop can
upload. Desktops keep working on their own data. Anything the missing phone already
downloaded stays on it.

1. [Turn the public API off](#kill-switch). It stays off until you turn it on;
   nothing turns it on by itself.
2. While it is off, `list-installations`, `invite` and `revoke-installation` do not
   work, and a revoke misleadingly says `no such installation`. So look for your
   notes and have your commands ready first. **Do not turn the API on just to count.**
3. **If you find the handle,** or every handle its rider may have used, and
   [Rule 3](#rule-3) allows it: turn the API on, wait until the check prints `404`, then
   revoke immediately. `no such installation` before then only means the API is still off.
   Then [check](#after-revoking-check-it-was-the-right-one). The missing device can read,
   and send any changes it is allowed to, from the moment the API is on until the revoke
   succeeds. If any check fails, turn it off again. The number of rows does not matter
   here.
4. **If not, stay off.** That is always safe. There are three ways back:
   - **Cut off only that rider,** if the latest attempt of every **other** rider is proven
     and your latest saved list has fewer than 64 rows. Turn the API on, and list. If there
     are fewer than 64 rows, revoke at once what the last point of [Rule 3](#rule-3) names.
     If not, turn the API off again. As in step 3, the missing device can read, and send
     any changes it is allowed to, until every revoke succeeds. Then check as in step 3.

   The other two cut off **every** desktop and phone. Each rider must then
   [enroll again](#enrolling-again), one at a time, and pair every phone again. Warn them
   first.
   - **Revoke everyone,** only if **all** of this is true:
     - you have a complete saved list (fewer than 64 rows);
     - nobody can have enrolled since you saved it;
     - its rows, plus one for **every** desktop account that must enroll again, total
       less than 64.

     Turn the API on and list. The list must match the saved one: if not, turn the API
     off again. Revoke every `active` handle, then list again: the same number of rows,
     and none `active`. If not, turn the API off again. The missing device can read, and
     send any changes it is allowed to, until its own handle is revoked. Then
     [check for room](#check-for-room-first) again before the first invitation.
   - **The list is full, you are not sure of it, or there is too little room:** revoking
     everyone cannot settle it. No command can show or revoke a hidden, unrecorded
     installation. Keep the API off. The last resort, which only the cloud's owner may
     choose, is to [reset every enrollment](#reset-every-enrollment).

#### Reset every enrollment

**Not tested on Azure.** This deletes the one table that holds every enrollment,
pairing and invitation, then lets a normal redeploy create it again, empty.

> **This cannot be undone.** Every desktop and phone is cut off for good, and RPE
> changes made on phones that no desktop has picked up yet are lost. Rides on the
> desktops are safe. The old cloud copies stay in storage, where no device can reach
> them.

1. Turn the public API off first and check that it prints `503`. Then, in the same
   terminal, with `STORAGE_NAME` set to the `storageName` in your parameter file, not
   the Function's own storage account:

   ```sh
   export STORAGE_NAME='YOUR_STORAGE_NAME'
   STORAGE_ID="$(az storage account show --name "$STORAGE_NAME" \
     --resource-group "$RESOURCE_GROUP" --query id --output tsv)"
   echo "$STORAGE_ID"
   TABLES="https://management.azure.com$STORAGE_ID/tableServices/default/tables"
   az rest --method get --url "$TABLES?api-version=2023-05-01" --query "value[].name" --output tsv
   ```

   The first line must contain your subscription ID, resource group and storage name.
   The rest must list `CloudAuth`, `CloudControl`, `CloudObjects` and `CloudReplay`. If
   not, stop. Delete only `CloudAuth`: `CloudControl` keeps the API off.
2. **Before deleting anything, check that you can redeploy.** Run
   [3A](#3a-redeploy-storage-intact) now, with the API still off. Go on only if it
   ends with `cloud deployment completed`. If it does not, stop and fix that first:
   nothing has been lost yet.
3. **The point of no return:**

   ```sh
   az rest --method delete --url "$TABLES/CloudAuth?api-version=2023-05-01"
   ```

   Run the last command of step 1 again. `CloudAuth` must be gone, which can take a
   minute, and the other three must still be there. If another one is missing, do not
   turn the API on.
4. Wait five minutes, then run [3A](#3a-redeploy-storage-intact) again with the same
   secrets. **If it does not end with `cloud deployment completed`, do not stop here:**
   wait ten minutes and run it again. Repeating it is safe. The API stays off.
5. Wait ten minutes for Azure to apply the permissions. List the tables again: all four
   must be there. The [kill switch check](#kill-switch) must still print `503`. Then turn
   the API on. `admin list-installations` must print `{"installations": []}`. That
   proves the missing device is cut off. If you have an old phone or desktop at hand,
   check that it can no longer update or generate a pairing code.
   - **If it prints an error,** the permissions may not be ready. Turn the API off,
     wait ten minutes and try again. If it still fails, turn the API off and run 3A
     again.
   - **If it lists any installation,** the reset did not work. Turn the API off and
     leave it off.
6. [Check for room](#check-for-room-first) for **all** the riders, then enroll them one
   at a time and [write down each handle](#write-each-handle-down). Even an empty list
   has room for only 63, and resetting again does not change that.

### If the operator token leaks

Someone holding it can enroll themselves and revoke everyone. They cannot read
other riders' data with it, or turn the public API back on.

1. [Turn the public API off](#kill-switch), so the token stops working.
2. Follow [3A](#3a-redeploy-storage-intact) with a new token. `admin version` works
   while the API is off.
3. Wait 15 minutes for any stolen invitation to expire, then turn the API on.
4. Count the rows and list, **before you send any invitation. The 64-row limit applies
   here too.** If the last point of [Rule 3](#rule-3) is met, revoke every handle it
   names, the intruder's among them. Then
   [check](#after-revoking-check-it-was-the-right-one).
5. A rider the intruder revoked needs a new invitation. First
   [check for room](#check-for-room-first) for **all** of them.
6. If the list is full, some rider's latest attempt is not proven, or there is too little
   room for everyone who needs a new invitation, turn the API off again. Do not guess
   which handle is the intruder's. Use step 4 of
   [Contain a missing device](#contain-a-missing-device).
   Leaving an unknown installation in place does not expose riders' data, but it can
   use your storage and budget.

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

Paste each saved secret at its silent prompt. To replace one, run the matching
`openssl` command in 3B, **save the output in the password manager first**, then
paste it.

**You are done only when the script ends with `cloud deployment completed`.** It prints
that only after the running cloud reports the build it should be running. This needs
[#549](https://github.com/poopaskoopa/wattracker/pull/549), so that page must say
**Merged**.

Do not edit `main.local.bicepparam` while the script runs; if you did, follow what it
prints. The next two cases are for a file that you did not edit.

**If the script fails but says that the Azure deployment succeeded,** the new version is
deployed, but the script could not confirm that it is running. The app may be slow to
start, may still run the old build, or, if you replaced the operator token, may still
hold the old one. `main.local.bicepparam` already matches what is deployed: do not change
it back.

1. Wait a few minutes, then run the version command that the script printed. It must
   show the commit that the script named.
2. If it fails or shows another commit, restart the active revision of both container apps
   in the Azure portal and try again.
3. Run the same `deploy_cloud.py` command again until it ends with `cloud deployment
   completed`. Repeating it is safe.

**If the script fails without saying that,** treat the redeploy as not done. The script
puts the old `readImage` and `syncImage` back if it had changed them. If it printed a
command to check the Azure deployment, run that until it no longer says `Running`. Fix
what the error names, then run the same `deploy_cloud.py` command again. Do not deploy
that file with `az` before then, or you could bring back the old image.

**If the script stops with `GitHub CLI failed`** but `gh auth status` is fine,
the image in the parameter file may be older than GitHub's 90 days of logs. Get
the current digest as in [3B step 4](#3b-rebuild-from-nothing), set both
`readImage` and `syncImage` to it, and run the script again. If the newest
publishing run is that old too, first run the command below and wait for the
**Publish cloud image** run to finish on GitHub's Actions page:

```sh
gh workflow run cloud-publish.yml --ref main
```

If the container apps **environment** was recreated, the address may have
changed. Go to [3C](#3c-if-the-cloud-address-changed).

### 3B. Rebuild from nothing

If only the storage account was lost, do the same steps but create only what is
missing. First look in the Azure portal under **Storage accounts > Restore**: a
deleted account can sometimes be recovered within 14 days, which keeps every
enrollment. **If `wattracker-vnet` still exists, do not run `az network vnet
create`:** it can remove the live network's subnets. Still run the `export`,
`az login` and `az account set` lines from DEPLOY.md section 1, with your
existing names, because later steps use them.

**Keep the same subscription, resource group name and `storageName` as before.**
The template's custom roles have fixed names, which Azure allows only once, but
their IDs come from those three. The old roles can outlive what you deleted, so a
different name will probably stop the deployment with
`RoleDefinitionWithSameNameExists`. A deleted storage name can also stay reserved,
reportedly for about 14 days. `az storage account check-name --name 'YOUR_STORAGE_NAME'`
shows whether it is free. If you cannot reuse the names, the template must be
changed, or the old roles, all named `Wattracker …`, deleted first. **Delete them
only if the old cloud is gone for good.** If Azure says a role still has
assignments, stop: a running cloud may be using it. None of this has been tested.

Every enrollment and pairing is gone. Each desktop needs a new invitation and
each phone a new pairing. [Check for room](#check-for-room-first) before the first one:
even an empty list has room for only 63.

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

   If the file sets `readCustomDomain` and the container apps environment is gone
   too, set `restrictIngressToCloudflare = false` and set `readCustomDomain`,
   `syncCustomDomain` and `customDomainCertificateName` to `''` for now. After
   step 8, follow `docs/cloudflare-front-door.md` again (added by
   [#549](https://github.com/poopaskoopa/wattracker/pull/549)) before connecting
   any desktop. If only the storage account was lost, leave them as they are.
4. **Image.** Get the current digest and verify it, using
   [Immutable cloud image handoff](../infra/azure/DEPLOY.md#immutable-cloud-image-handoff).
   For `COMMIT`, use the output of `git rev-parse HEAD` on current `main`.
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
7. **Read the new address.** This prints the custom domain if the cloud accepts
   only Cloudflare, and the Azure hostname otherwise:

   ```sh
   export WATTRACKER_CLOUD_READ_ENDPOINT="https://$(az containerapp show --name wattracker-read \
     --resource-group "$RESOURCE_GROUP" \
     --query 'properties.configuration.ingress.[ipSecurityRestrictions && customDomains[0].name || fqdn] | [0]' --output tsv)"
   echo "$WATTRACKER_CLOUD_READ_ENDPOINT"
   ```

8. **Check.** `admin version` prints a commit, and `admin list-installations`
   prints `{"installations": []}`.
9. Continue with [3C](#3c-if-the-cloud-address-changed), **even if the address is the
   same:** every desktop must enroll again.

### 3C. If the cloud address changed

Compare the new address with the one you had, and follow the first line that fits:

- **Your phones use a custom domain through Cloudflare:** do not change the apps. Point
  the domain's DNS records at the new Azure hostnames as in
  `docs/cloudflare-front-door.md`. With new storage, go to step 3. With the old storage,
  you are done.
- **Same address, new storage:** the phone apps are fine, but every enrollment is gone.
  Go to step 3.
- **Same address, old storage:** there is nothing to do here.
- **Different address:** the phone apps have the address built in, so pairing again is not
  enough. Start at step 1.

1. Set the new host, without `https://`, in both release environments. Each
   command prompts for the value:

   ```sh
   gh secret set WATTRACKER_IOS_API_HOST --env ios-code-signing
   gh secret set WATTRACKER_ANDROID_CLOUD_AUTHORITY --env android-code-signing
   ```

2. Ship new builds: [rebuilding the phone apps](#rebuilding-the-phone-apps).
3. **Owner:** [check for room](#check-for-room-first) for **every** desktop account
   before the first invitation. If the storage is the old one, the old rows still count.
4. [Enroll every desktop again](#enrolling-again) with a new invitation, one at a time,
   and pair every phone again (step 5), with the new build if you shipped one. If the
   storage is new, there is no old handle to revoke.

### Kill switch

The budget turns the public API off by itself. You can also turn it off to
[contain a missing device](#contain-a-missing-device). It does not reset itself,
even in a new month, and redeploying does not clear it. While the API is off, `invite`,
`list-installations` and `revoke-installation` fail with misleading errors.

Set up first, in one terminal:

```sh
az login
az account set --subscription 'YOUR_SUBSCRIPTION_ID'
export RESOURCE_GROUP='YOUR_RESOURCE_GROUP'
export FUNCTION_APP_NAME='YOUR_FUNCTION_APP'
export WATTRACKER_CLOUD_READ_ENDPOINT='https://READ_APP_HOST'
read -rs WATTRACKER_BUDGET_HOOK_TOKEN
FUNCTION_HOST="$(az functionapp show --name "$FUNCTION_APP_NAME" \
  --resource-group "$RESOURCE_GROUP" --query properties.defaultHostName --output tsv)"
FUNCTION_HOST_KEY="$(az functionapp keys list --name "$FUNCTION_APP_NAME" \
  --resource-group "$RESOURCE_GROUP" --query functionKeys.default --output tsv)"
```

**Turn the public API off:**

```sh
curl --fail-with-body --request POST --data '' "https://$FUNCTION_HOST/budget/disable-public-api" \
  --header "x-functions-key: $FUNCTION_HOST_KEY"
```

**Turn it back on.** If the budget turned it off, find out what spent the money
first:

```sh
curl --fail-with-body --request POST --data '' "https://$FUNCTION_HOST/budget/clear" \
  --header "x-functions-key: $FUNCTION_HOST_KEY" \
  --header "X-Wattracker-Budget-Token: $WATTRACKER_BUDGET_HOOK_TOKEN"
```

Each must print `{"status":"ok"}` and takes up to 30 seconds to apply. **Check it,**
repeating until it prints `503` for off or `404` for on:

```sh
curl --silent --output /dev/null --write-out '%{http_code}\n' "$WATTRACKER_CLOUD_READ_ENDPOINT/api/v1/context"
```

The same 503 appears when the apps cannot read their storage. If it continues
a few minutes after a successful clear, check the storage account and its
permissions, then try [3A](#3a-redeploy-storage-intact).

## 4. Connect a desktop to the cloud

1. **Owner:** [check for room](#check-for-room-first) for everyone you plan to enroll,
   not just this rider. Then follow [Write each handle down](#write-each-handle-down) from
   its step 2, and send the rider the invitation and the read endpoint privately. The
   invitation works once, for 15 minutes.
2. **Rider:** open Settings in **one** tab only, and write down what **Last successful
   push** says now: a time, or `Never`. In **Settings > Cloud sync**, fill in **Cloud read
   endpoint** and **Enrollment invitation**, tick **Enable cloud sync**, and click **Save
   cloud settings** once.
3. **Rider, first report:** when the page comes back, **before you click or reload
   anything,** write down any error message, and what **Last successful push** and
   **Enrollment** say now. **Tell the owner all of this straight away,** with what you wrote
   down in step 2, also if you are not sure. Do not wait for a push. After an error, do not
   click **Save cloud settings** with the invitation box empty: that looks fine but does not
   enroll you. If you try the invitation again, report again in the same way.
4. **Owner:** follow [Write each handle down](#write-each-handle-down) from its step 5, as
   soon as you have the first report.
5. **Rider, second report:** only if there was no error and **Last successful push** said
   `Never`. Keep reloading. Tell the owner as soon as a time appears. If it still says
   `Never` after 30 minutes, tell the owner that, and what **Status** says. Sync runs every
   15 minutes, so that is time for at least two tries.

### Enrolling again

**For any reason,** that desktop needs a build that includes
[#541](https://github.com/poopaskoopa/wattracker/pull/541). Without it, enrolling
again reports success but uploads almost nothing.

**Every enrollment adds a row to the owner's list,** and one that seemed to fail may
have too. **Owner: [check for room](#check-for-room-first) before every new invitation**
mentioned below.

**Enrolling again does not disconnect phones paired before.** They keep reading
the old cloud copy, which no longer updates, until the owner revokes the old
installation. This desktop can no longer see or revoke them. So, every time you
enroll again:

1. **Is a phone or computer lost or stolen, or should a phone lose access?** Follow
   [Lost or stolen phone](#lost-or-stolen-phone) **now, before you enroll**.
   Afterwards this desktop can no longer do it.
2. **Owner, required:** once the new enrollment is [proven](#rule-1), and not before,
   revoke the old handle and any unknown ones as [Rule 3](#rule-3) allows, with
   `admin revoke-installation HANDLE`, then
   [check](#after-revoking-check-it-was-the-right-one). This cuts off the old
   phones. It does not delete the old installation's cloud data, and there is no
   command that does. (Settings may offer **Delete all cloud data**. It covers only the
   installation enrolled now, so to use it on the old one, do that before enrolling
   again.)
3. **On each phone you still have:** **Settings > Remove this device**, then pair
   it again ([step 5](#5-phone)). Click **Generate pairing code** for a fresh code;
   do not use one from a screenshot or from a page that was already open.

**Reload Settings after enrolling again or restarting the app.** The form to delete all
cloud data names the cloud it will empty, and works only for the installation that page
showed. A page that was already open deletes nothing and asks you to confirm again.

**If Settings says `Busy with another cloud operation. Reload this page in a minute.`,**
do that. It is replacing the enrollment, so it cannot say yet whether this desktop is
enrolled. `Another cloud operation is still running` means that your click did nothing:
try again in a minute. An invitation you entered is not used up.

If you run from source, install with `pip install -e '.[desktop,ble]'` as in the
quickstart. `./start.sh` alone does not install what enrolling needs.

Each WatTracker account on the computer needs its own invitation. The
computer's clock must be correct to within five minutes.

**After restoring an older database, always enroll again,** even if Settings
says **Enrolled**. Otherwise the cloud can reject every upload, and Settings
shows `cloud sync failed (409)`.

**If Settings says `Cloud enrollment is not complete`,** unlock the computer's keychain
and try again. If it still says so, or the app quit while enrolling or was restarted
since, enroll again with a new invitation. For `Cloud sync endpoint is not
configured`, go straight to a new invitation.

**If enrolling keeps saying `OS secure credential storage is unavailable`** although
the keychain is unlocked, allow WatTracker access when macOS asks, and try the same
invitation again. If that invitation is refused, ask for a new one.

**Last resort on a Mac, not tested.** Only if it still refuses, you have a new
invitation, and with cloud sync on this desktop can no longer sync or give a pairing
code. **Never do this on a desktop that works:** it destroys that enrollment, and only
the owner could then revoke it. Find your rider's number `N`:

```sh
sqlite3 ~/.wattracker/wattracker.db "SELECT id, username FROM users"
```

Quit WatTracker. In **Keychain Access**, delete only the `wattracker.cloud` entry whose
account is `writer-credentials:user:N`, then enroll. If you are not sure which entry
is yours, stop. If enrolling still refuses afterwards, stop too: deleting more entries
will not help.

## 5. Phone

Nothing on the phone needs backing up. Pairing connects it to whichever
rider's desktop made the code, so there is no user ID to re-enter.

### Lost or stolen phone

Do this first. Until it is cut off, the phone can keep reading that rider's data.

- **The phone was paired from this desktop, which has not enrolled again, or tried to,
  since then:** on the desktop, open **Settings > Cloud sync > Refresh paired devices**,
  then **Revoke** beside the phone. This works even with sync turned off. It must say
  `Paired device revoked.` If two entries have the same name, revoke both, then pair the
  phone you still have again.
- **The computer is missing, the desktop enrolled again or you are not sure, it does not
  list the phone, or revoking fails:** only the cloud's owner can cut it off. A phone with
  the same name in the list may be a different one. Call them now. **Owner:**
  - **Your notes cover every attempt of that rider, and [Rule 2](#rule-2) lets you use
    them:** run `admin revoke-installation HANDLE` for the handle the phone was paired
    under. If any attempt of theirs that added a handle was never proven, or you are
    unsure which handle it was, revoke **all** of theirs, including every unknown handle
    from their attempts. If an unknown one came from a time when several riders were
    enrolling, contain it instead, unless every one of those riders now has a later proven
    attempt.

    If this person uses more than one computer or WatTracker account and you are not sure
    which one paired the phone, do this for **all** of them.

    For a missing **computer**, do this for **every** WatTracker account on it.

    Then [check it was the right one](#after-revoking-check-it-was-the-right-one). If the
    rider's desktop still used one of these handles, it is cut off too:
    [enroll it again](#enrolling-again), after
    [checking for room](#check-for-room-first).
  - **Otherwise** [contain it](#contain-a-missing-device) first, then work out which it is.
    Do not revoke by guessing: that can cut off other riders and leave the missing phone
    working.

### Set up a phone

1. **Install.**
   - **iOS:** install TestFlight, sign in with the invited Apple account, and
     install WatTracker. The owner adds testers in App Store Connect.
     TestFlight builds expire after 90 days.
   - **Android:** install from Google Play with the opt-in link for
     internal testing; the owner adds testers in Play Console. As of
     2026-12-23 no release has been published this way (#199), so the owner
     must first cut one, below.
2. **Already paired before?** On the phone, **Settings > Remove this device**.
3. **On the desktop:** **Settings > Cloud sync > Generate pairing code**.
4. **On the phone:** choose the cloud data source. On iPhone or iPad, scan the QR
   code or type the code. On Android, type the code. It works once, for 10
   minutes.
5. **Check** that the phone shows your latest ride.
6. **Replacing a phone?** On the desktop, **Refresh paired devices**, then
   **Revoke** beside the old one. A phone paired before this desktop last
   enrolled is not listed; the owner must revoke the old handle as
   [Rule 3](#rule-3) allows.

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
- [ ] **Owner:** every rider's current handle is written down, and each replaced one
      has been revoked and [checked](#after-revoking-check-it-was-the-right-one).
- [ ] A new copy of the data folder is stored off this computer.
