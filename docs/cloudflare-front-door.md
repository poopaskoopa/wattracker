# Putting Cloudflare in front of the cloud

This runbook makes ordinary strangers' traffic, such as scanners, stop at
Cloudflare instead of waking the Azure apps. At the end, both Container Apps
accept connections only from Cloudflare's addresses, and Cloudflare forwards
only the API's paths.

**It is a filter, not a wall.** All Cloudflare customers share those addresses.
Anyone who knows an Azure hostname can send requests to it through their own
Cloudflare account, past every rule below. That can cost you money. It gives no
access to data: the app still checks every request itself. See
[What this does not stop](#what-this-does-not-stop).

Nothing here has been run against Azure or Cloudflare. Bicep was compiled and
evaluated offline; everything marked **unverified** below is confirmed only when
you run it.

**The one rule: do Part F last.** Until then the old Azure hostname keeps
working, so you can stop after any step and existing desktops and phones carry on. The one
exception: do not enroll a desktop between Part B step 5 and the end of Part D. Part F turns the
Azure hostname off for everyone.

| | Before | After |
|---|---|---|
| Phones, desktop enrollment and pairing, operator CLI | Azure hostname of `wattracker-read` | `cloud.wattracker.com` |
| Desktop uploads | Azure hostname of `wattracker-sync` | `sync.wattracker.com` |

Replace `wattracker.com` with your own domain if it differs. Do not use
`api.wattracker.com`: it is the checked-in placeholder, and the iOS release
refuses it. Never commit or paste the real `*.azurecontainerapps.io` hostnames
into GitHub.

Run one command at a time, from the repository root, in one terminal window.

## Before you start

- [ ] PR #541 ("Republish everything after a desktop re-enrolls") is merged,
      **and** the desktop app you run was built after it. Without it, Part E
      reports success and leaves the cloud empty.
- [ ] The domain is active in Cloudflare on the Free plan or higher.
- [ ] Your `infra/azure/main.local.bicepparam` works today with
      `scripts/deploy_cloud.py` (see [DEPLOY.md](../infra/azure/DEPLOY.md)).
- [ ] `cosign` is installed. It checks who published an image. You need it only
      for [The two apps run different images](#the-two-apps-run-different-images),
      but install it now, not during an emergency:

      ```sh
      /opt/homebrew/bin/brew install cosign
      ```

- [ ] You will not edit `main.local.bicepparam` while the deployment script
      runs. If you do, it keeps your edit; follow what it prints.

Then set up this terminal window. If you open a new one later, do this again,
but once Part D is done use `https://cloud.wattracker.com` for
`WATTRACKER_CLOUD_READ_ENDPOINT`. The window holds two secrets, so close it when
you finish.

```sh
az login
```

This prints the resource group to use in the next command:

```sh
az containerapp list --query "[?name=='wattracker-read'].resourceGroup" --output tsv
```

```sh
export RESOURCE_GROUP='TODO_RESOURCE_GROUP'
```

The parameter file reads two secrets from the environment. **Use the values the
cloud already has,** so this deployment changes nothing else. A new server
secret would not unpair anything, but the operator token must match the one you
use for the operator commands.
These commands copy the live values from Azure without printing them; your
password manager should hold the same ones.

```sh
export WATTRACKER_CLOUD_SERVER_SECRET="$(az containerapp secret show --name wattracker-read --resource-group "$RESOURCE_GROUP" --secret-name cloud-server-secret --query value --output tsv)"
```

```sh
export WATTRACKER_OPERATOR_TOKEN="$(az containerapp secret show --name wattracker-read --resource-group "$RESOURCE_GROUP" --secret-name operator-token --query value --output tsv)"
```

This must print `ready`:

```sh
test -n "$WATTRACKER_CLOUD_SERVER_SECRET" && test -n "$WATTRACKER_OPERATOR_TOKEN" && echo ready
```

Only if your parameter file sets `staticRepositoryUrl`, also export
`WATTRACKER_STATIC_REPOSITORY_TOKEN`: the GitHub token you made for that site.

The operator CLI reads the same operator token under another name, and needs the
address of the read app. For now that is the Azure hostname; Part D changes it.

```sh
export WATTRACKER_CLOUD_OPERATOR_TOKEN="$WATTRACKER_OPERATOR_TOKEN"
```

```sh
export WATTRACKER_CLOUD_READ_ENDPOINT="https://$(az containerapp show --name wattracker-read --resource-group "$RESOURCE_GROUP" --query properties.configuration.ingress.fqdn --output tsv)"
```

**Check the installation list now, before you change anything.** Part E enrolls
every desktop again. Each enrollment adds a row to a list that shows at most 64,
and revoking does not free a row.

In this guide a **rider** is one WatTracker account on one computer, as in
[the handle rules](disaster-recovery.md#the-three-handle-rules). A person with two
computers or two accounts is two riders: prove, check and revoke for each one
separately.

1. [Check for room](disaster-recovery.md#check-for-room-first) for **every** rider.
   If there is no room, stop. Do not start this guide, and do not delete anything
   to make room.

   **Undo > Everything** needs one more row for each rider. If the rows now plus
   **twice** the number of riders reach 64, you will not be able to finish it.
   Every failed try can use a row too, so leave some spare. Decide now whether you
   accept that.

2. List, and save the full output.

   ```sh
   .venv/bin/python -m wattracker.cloud.admin list-installations
   ```

3. In your private notes, write one line for each rider: the person, the
   computer, the WatTracker account and the handle it uses now. **Being on the
   list does not prove whose a handle is.** Write a handle only if it is proven:
   - your notes from its enrollment prove it, under
     [Rules 1 and 2](disaster-recovery.md#the-three-handle-rules); or
   - you have only ever invited one rider, and it passes **No notes yet?** at the
     end of [Write each handle down](disaster-recovery.md#write-each-handle-down).

   Otherwise write "unknown". Do not enroll anyone now to find out: Part E does
   that, and says when an unknown handle can go.

Until Part E, send no invitation.

## Part A. Certificate between Cloudflare and Azure

Cloudflare issues a free Origin CA certificate that only Cloudflare trusts. It
is uploaded to the Container Apps environment by hand, and the template refers
to it by name. The private key is made on your Mac, goes to Azure over TLS, and
is then deleted. It is never in the repository, the parameter file or a command
argument.

Azure's own free managed certificate does not work here. Microsoft says a CNAME
through Cloudflare "blocks certificate issuance and renewal", and that DigiCert
must be able to reach the app, which Part F prevents
([requirements](https://learn.microsoft.com/en-us/azure/container-apps/custom-domains-managed-certificates#free-certificate-requirements)).

1. Make a private folder.

   ```sh
   export CERT_DIR="$(mktemp -d)"
   ```

2. Make the key and the signing request.

   ```sh
   openssl req -new -newkey rsa:2048 -nodes -keyout "$CERT_DIR/origin.key" -out "$CERT_DIR/origin.csr" -subj "/CN=cloud.wattracker.com"
   ```

3. Copy the request. It holds no secret.

   ```sh
   pbcopy < "$CERT_DIR/origin.csr"
   ```

4. In Cloudflare, open the domain, then **SSL/TLS > Origin Server > Create
   Certificate**.
   - Choose **Use my private key and CSR** and paste.
   - Replace the default hostnames with exactly these two:
     `cloud.wattracker.com` and `sync.wattracker.com`.
   - Keep the longest validity and write the expiry date in your calendar.
     Cloudflare sends no reminder, and an expired certificate is an outage.
   - Select **Create** and keep the **PEM** format. Leave the page open.

5. Paste this command into the terminal **without pressing Return**. Then copy
   the certificate from Cloudflare, come back, and press Return. (Copying the
   command after the certificate would save the command instead.)

   ```sh
   pbpaste > "$CERT_DIR/origin.crt"
   ```

6. Check that it belongs to your key. This must print `match`
   with no error above it.

   ```sh
   diff <(openssl x509 -in "$CERT_DIR/origin.crt" -pubkey -noout) <(openssl pkey -in "$CERT_DIR/origin.key" -pubout) && echo match
   ```

7. Join the certificate and the key into one file.

   ```sh
   { cat "$CERT_DIR/origin.crt"; echo; cat "$CERT_DIR/origin.key"; } > "$CERT_DIR/origin.pem"
   ```

8. Upload it. (**Unverified:** the CLI accepts this file format, but Azure has
   not been asked to.)

   ```sh
   az containerapp env certificate upload --name wattracker-aca-env --resource-group "$RESOURCE_GROUP" --certificate-file "$CERT_DIR/origin.pem" --certificate-name wattracker-cloudflare-origin --query properties.provisioningState --output tsv
   ```

9. Confirm the name, state and expiry.

   ```sh
   az containerapp env certificate list --name wattracker-aca-env --resource-group "$RESOURCE_GROUP" --query "[].{name:name, state:properties.provisioningState, expires:properties.expirationDate}" --output table
   ```

10. Delete the local copy. If you ever need it again, make a new one.

    ```sh
    rm -rf -- "${CERT_DIR:?}"
    ```

## Part B. Prove to Azure that you own the names

1. Get the verification code. It is the same for both apps; if the two lines
   differ, use each app's own.

   ```sh
   az containerapp show --name wattracker-read --resource-group "$RESOURCE_GROUP" --query properties.customDomainVerificationId --output tsv
   ```

   ```sh
   az containerapp show --name wattracker-sync --resource-group "$RESOURCE_GROUP" --query properties.customDomainVerificationId --output tsv
   ```

2. In Cloudflare, **DNS > Records**, add two **TXT** records with that code as
   the content: `asuid.cloud` and `asuid.sync`.

3. Wait until both print the code.

   ```sh
   dig +short TXT asuid.cloud.wattracker.com
   ```

   ```sh
   dig +short TXT asuid.sync.wattracker.com
   ```

4. In `infra/azure/main.local.bicepparam`, set these four parameters. If a line
   is already there, change its value; add it only if it is missing, because a
   parameter written twice is an error. Leave the restriction off.

   ```bicep
   param readCustomDomain = 'cloud.wattracker.com'
   param syncCustomDomain = 'sync.wattracker.com'
   param customDomainCertificateName = 'wattracker-cloudflare-origin'
   param restrictIngressToCloudflare = false
   ```

   Keep this file simple: `//` comments, and one `param NAME = VALUE` on each
   line. The tools stop if they cannot be sure which settings count, for example
   when a line is inside `/* */`. The exact rules are in
   [DEPLOY.md](../infra/azure/DEPLOY.md#what-the-parameter-file-may-contain).

   Write bare hostnames, without `https://`. The first three go together. If one
   is missing or malformed, the deployment stops before it changes anything.
   From now on keep them in the file: a deployment without
   them removes the names from the apps.

5. Deploy from an up-to-date, clean `main`. The first deployment after this
   change was merged usually carries a new cloud image as well, and the script
   then updates both image lines in your parameter file by itself. That image
   must be published first, so check that the newest run says `completed` and
   `success`:

   ```sh
   /opt/homebrew/bin/gh run list --workflow cloud-publish.yml --branch main --limit 1
   ```

   `--always-deploy` makes the script deploy the new settings even when the
   image is already current, as it is in Part F.

   ```sh
   .venv/bin/python scripts/deploy_cloud.py infra/azure/main.local.bicepparam --resource-group "$RESOURCE_GROUP" --always-deploy
   ```

   You are done when the last line is `cloud deployment completed`. The script
   prints it only after the read app reports the build it should be running. It
   waits about two minutes for that.

   If it says the deployment **succeeded** but the version could not be
   confirmed, do not undo anything. The app may still be starting. Wait a few
   minutes, run the check it prints, and compare the commit with the one it
   names. Running the same deployment command again is safe too.

   **Unverified:** that Azure accepts the names with only the TXT records, before
   the CNAME records of Part D exist. If the deployment **failed**, nobody is
   locked out: the restriction is off and the Azure hostnames still work. See
   why:

   ```sh
   az deployment group show --name wattracker-cloud --resource-group "$RESOURCE_GROUP" --query properties.error --output json
   ```

   If the script said `Azure deployment validation failed`, nothing was changed,
   and the command above shows an older deployment. Use this one instead:

   ```sh
   az deployment group validate --resource-group "$RESOURCE_GROUP" --parameters infra/azure/main.local.bicepparam --output none
   ```

   If it is about a domain or a TXT record, repeat step 3, wait ten minutes and
   deploy once more. If Azure still refuses, set the three domain parameters back
   to `''`, deploy, and stop here. That removes the names again, and phones and
   desktops notice nothing. The error can contain your subscription ID, so do not
   post it publicly.

6. Confirm both names show `SniEnabled`.

   ```sh
   az containerapp show --name wattracker-read --resource-group "$RESOURCE_GROUP" --query "properties.configuration.ingress.customDomains[].{name:name, binding:bindingType}" --output table
   ```

   ```sh
   az containerapp show --name wattracker-sync --resource-group "$RESOURCE_GROUP" --query "properties.configuration.ingress.customDomains[].{name:name, binding:bindingType}" --output table
   ```

Phones and desktops still use the Azure hostname and notice nothing. New
desktop enrollments now receive `https://sync.wattracker.com`, which does not work
until Part D, so do not enroll a desktop before then.

## Part C. Cloudflare rules, before any traffic arrives

Set these up before the DNS records in Part D, so the names are never open
without them. They fit the Free plan, which allows 5 custom rules, 10
configuration rules, 10 cache rules and 1 rate limiting rule. This uses one of
each.

Leave zone-wide settings alone where a rule can do the job; a zone-wide change
also hits any other site on the domain.

1. **Bot Fight Mode: off** (**Security > Settings**). It applies to the whole
   domain, no rule can exempt a hostname from it, and it "may challenge API or
   mobile app traffic". The apps cannot answer a challenge.

2. **Configuration rule** (**Rules > Overview > Create rule > Configuration
   Rule**). Match with this expression:

   ```text
   (lower(http.host) contains "cloud.wattracker.com" or lower(http.host) contains "sync.wattracker.com")
   ```

   The rules use `lower(...)` and `contains` because comparisons are
   case-sensitive and Cloudflare documents `http.host` as the header the client
   sent. An odd spelling, or a port added to the name, must not slip past.

   Then set:
   - **SSL: Strict**. Cloudflare checks Azure's certificate, and a missing
     binding becomes an error instead of an answer from the wrong place.
   - **Browser Integrity Check: Off**. It blocks Python's default user agent
     with error 1010, and installed desktop apps still send that one.
   - **I'm Under Attack: Off**, if it is offered.

3. **Cache rule** (**Caching > Cache Rules**), **Cache eligibility: Bypass
   cache**, with the same expression as step 2. JSON is not cached by default
   and the API sends `no-store`; this rule keeps rider data out of the edge even
   if either changes.

4. **Custom rule** (**Security > Security rules > Custom rules**), action
   **Block**. It refuses plain HTTP and every path that does not start like an
   API path, so scanners asking for `/` or `/.env` never reach Azure. Choose **Edit
   expression** and paste:

   ```text
   ((lower(http.host) contains "cloud.wattracker.com" or lower(http.host) contains "sync.wattracker.com") and not ssl)
   or (lower(http.host) contains "cloud.wattracker.com" and not (
     starts_with(http.request.uri.path, "/api/v1/account/wipe")
     or starts_with(http.request.uri.path, "/api/v1/admin/")
     or starts_with(http.request.uri.path, "/api/v1/context")
     or starts_with(http.request.uri.path, "/api/v1/devices")
     or starts_with(http.request.uri.path, "/api/v1/edits")
     or starts_with(http.request.uri.path, "/api/v1/enrollment/")
   ))
   or (lower(http.host) contains "sync.wattracker.com" and not (
     starts_with(http.request.uri.path, "/api/v1/admin/version")
     or starts_with(http.request.uri.path, "/api/v1/sync/")
   ))
   ```

   `tests/test_cloudflare_ingress.py` compares this block with the routes the
   app really serves. A new route family needs a line here and in Cloudflare.

5. **Rate limiting rule** (**Security > Security rules > Rate limiting
   rules**). The Free plan matches on path only, so it covers the whole domain:

   ```text
   starts_with(http.request.uri.path, "/api/v1/")
   ```

   - Same characteristics: **IP**
   - When rate exceeds: **300 requests** per **10 seconds**
   - Action: **Block**, for **10 seconds**

   Why 300: the desktop uploads one page at a time and the phones read one page
   at a time (two while a ride opens). At an optimistic 100 ms per request that
   is about 100 requests in 10 seconds per device, so a first full upload plus
   two phones refreshing behind one home address still fits. Real requests wait
   on storage and are slower. A limited phone or desktop backs off and retries;
   it is never unpaired.

## Part D. Point the names at Azure and check them

1. Get the two Azure hostnames.

   ```sh
   az containerapp show --name wattracker-read --resource-group "$RESOURCE_GROUP" --query properties.configuration.ingress.fqdn --output tsv
   ```

   ```sh
   az containerapp show --name wattracker-sync --resource-group "$RESOURCE_GROUP" --query properties.configuration.ingress.fqdn --output tsv
   ```

2. In Cloudflare, **DNS > Records**, add two **CNAME** records with **Proxy
   status: Proxied** (orange cloud): `cloud` to the first hostname and `sync` to
   the second. Keep them proxied. Phones do not trust the Origin CA certificate
   they would see with the orange cloud off.

3. The read app answers through Cloudflare. Expect `HTTP/2 404`, a `cf-ray`
   header, `cf-cache-status` absent, `DYNAMIC` or `BYPASS` (never `HIT`), and
   the body `{"detail":"not found"}`. The first try can take 40 seconds while
   Azure wakes up.

   ```sh
   curl -sSi https://cloud.wattracker.com/api/v1/context
   ```

4. The sync app answers. Expect `401` and
   `{"detail":"writer authorization required"}`.

   ```sh
   curl -sSi https://sync.wattracker.com/api/v1/sync/status
   ```

5. Unknown paths are blocked, however the name is spelled. Expect `403` from
   both.

   ```sh
   curl -sS -o /dev/null -w '%{http_code}\n' https://cloud.wattracker.com/
   ```

   ```sh
   curl -sS -o /dev/null -w '%{http_code}\n' -H 'Host: CLOUD.wattracker.com' https://cloud.wattracker.com/
   ```

   Plain HTTP is refused on both names. Expect `403`, or `301` if your domain
   has **Always Use HTTPS** on.

   ```sh
   curl -sS -o /dev/null -w '%{http_code}\n' http://cloud.wattracker.com/api/v1/context
   ```

   ```sh
   curl -sS -o /dev/null -w '%{http_code}\n' http://sync.wattracker.com/api/v1/sync/status
   ```

6. The operator CLI works on both. Each prints the running commit.

   ```sh
   .venv/bin/python -m wattracker.cloud.admin version --endpoint https://cloud.wattracker.com
   ```

   ```sh
   .venv/bin/python -m wattracker.cloud.admin version --endpoint https://sync.wattracker.com
   ```

7. An installed desktop's user agent is let through. Expect `404`; a `403` here
   means Browser Integrity Check or Bot Fight Mode is still on.

   ```sh
   curl -sS -o /dev/null -w '%{http_code}\n' -A 'Python-urllib/3.12' https://cloud.wattracker.com/api/v1/context
   ```

8. Use the new name for the operator CLI from now on. Change it wherever your
   shell sets it too.

   ```sh
   export WATTRACKER_CLOUD_READ_ENDPOINT='https://cloud.wattracker.com'
   ```

If a step fails, see [What an error means](#what-an-error-means). Nobody
depends on the new names yet.

## Part E. Move every client

Do all of this before Part F. A client left on the Azure hostname stops working
there.

1. **iOS.** Set the release host. Type `cloud.wattracker.com` at the prompt.

   ```sh
   /opt/homebrew/bin/gh secret set WATTRACKER_IOS_API_HOST --env ios-code-signing
   ```

   Changing a secret does not ship a build. Push the next `ios-v*` tag on the
   tip of `main`, as in [ios-testflight.md](ios-testflight.md). If
   `ios/WatTracker/Config/Production.local.xcconfig` exists on your Mac, change
   its `WATTRACKER_API_HOST` as well.

2. **Android**, if anyone uses it. Same value, then a new release, as in
   [android-distribution.md](android-distribution.md).

   ```sh
   /opt/homebrew/bin/gh secret set WATTRACKER_ANDROID_CLOUD_AUTHORITY --env android-code-signing
   ```

3. Install the new build on every phone. On an iPhone, **Settings** should show
   **Paired with** `cloud.wattracker.com`; Android does not show the host. The
   pairing survives the update, so the phone should still load data.

4. **Each rider, one at a time.** Their desktop stored the Azure hostnames when it
   enrolled, and today the only way to change them is to enroll again. Do this for
   each WatTracker account on each computer.

   1. Before the first invitation,
      [check for room](disaster-recovery.md#check-for-room-first) again, for
      **every** rider still to enroll. If there is no room, stop and send none.
      The Azure hostname keeps working until Part F.
   2. Is one of this rider's phones or computers lost or stolen, or should a phone
      lose access? Follow
      [Lost or stolen phone](disaster-recovery.md#lost-or-stolen-phone) **now**.
      After enrolling again, their desktop can no longer do it.
   3. List again and save the full output. Note this attempt as "not proven", as in
      [Write each handle down](disaster-recovery.md#write-each-handle-down). Then
      print one invitation:

      ```sh
      .venv/bin/python -m wattracker.cloud.admin invite
      ```

   4. The rider first writes down what **Last successful push** says. In the desktop
      app, **Settings > Cloud sync**, they set the read endpoint to
      `https://cloud.wattracker.com`, paste the invitation, tick **Enable cloud
      sync**, and click **Save cloud settings** once.
   5. When the page comes back, and before clicking or reloading anything, the rider
      **tells you straight away** what it says, as in
      [the first report](disaster-recovery.md#4-connect-a-desktop-to-the-cloud).
      They do not wait for a push.
   6. As soon as you have that report, list again and decide as in
      [Write each handle down](disaster-recovery.md#write-each-handle-down). Go on
      only when the attempt is [proven](disaster-recovery.md#rule-1). Then replace
      "not proven", and any "unknown" note for that handle, with the new handle and
      the number of rows, and save this list. Proof may need a second report, after a
      push or 30 minutes. After the first report, the rider may select **Sync now**
      to push sooner.

      **Not proven?** Follow the table there to its end before you invite anyone.
      Until an attempt is proven, pair none of this rider's phones again, revoke
      nothing of theirs, and do not start Part F. A failed attempt can use a row
      too, so check for room again before every new invitation.
   7. Wait until **Pending objects** reaches 0. This first upload sends everything
      again.

   Do step 5 for this rider's phones. Then start again here with the next
   rider, also when that is another account or computer of the same person.

5. **Pair every phone again.** Enrolling creates a new, separate cloud space,
   and phones paired before it stay on the old one. A phone that is still paired
   does not offer to pair, so remove the old pairing on it first. Do this only
   when step 4 has proven the new enrollment, and before step 6, while the cloud
   still recognises the phone.

   On an iPhone or iPad:
   1. Open **Settings** and set **Read data from** to **Cloud**. With **This
      desktop** selected, the next button removes that pairing instead.
   2. Tap **Remove this device**, then **Remove**. The pairing screen opens.
   3. On the desktop, select **Generate pairing code**.
   4. On the phone, keep **Data source** on **Cloud**, scan the QR code or type
      the code, and tap **Pair**.

   On Android:
   1. Open **Settings** and select the **Cloud** tab under **Backend Source**.
   2. Tap **Remove this device**. It acts at once, without asking. The panel
      changes to **Pair Cloud Device**. A note that the server could not confirm
      is fine here.
   3. On the desktop, select **Generate pairing code**.
   4. On the phone, type the code and tap **Pair Device**.

   Then check that a recent ride appears. If you read from the desktop directly
   before, switch that setting back.

6. Revoke the old installation. **This is permanent,** and a wrong handle cuts off
   another rider, maybe another account of the same person. Being on the list you
   saved at the start is not enough. Revoke a handle only if **all** of this is true:
   - This rider's latest attempt is proven.
   - Every phone paired from this account that they still use is paired again and
     shows a recent ride.
   - [Rule 3](disaster-recovery.md#rule-3) allows it, in one of these two ways:
     - Your notes prove that this rider used this handle and has replaced it.
     - The handle is `active` and is **not the newest proven handle** of any rider
       you keep connected, the list has fewer than 64 rows, and the latest attempt
       of **every** rider you keep connected is proven. That includes riders who
       have not moved yet and this person's other accounts and computers. Only this
       way may an "unknown" handle go. It can be any rider's, so first do step 5 for
       **every** rider who has moved.

   If not, leave the handle alone. It does not hold up Part F.

   Read [After revoking, check it was the right one](disaster-recovery.md#after-revoking-check-it-was-the-right-one)
   first, because it starts before you revoke. Then list, revoke, and do its checks.
   Every other rider must still be able to generate a pairing code, also this
   person's other accounts and computers.

   ```sh
   .venv/bin/python -m wattracker.cloud.admin list-installations
   ```

   ```sh
   .venv/bin/python -m wattracker.cloud.admin revoke-installation TODO_OLD_OPERATOR_HANDLE
   ```

   This also cuts off anything still paired to the old space. Its stored data
   stays in Azure.

**Could the desktop change its address without enrolling again?** Yes, safely.
The signature covers the method, path, body, time and account, not the hostname,
and both names reach the same apps and storage. An "edit endpoint" control in the
desktop would keep every pairing. It does not exist yet; do not edit the
database by hand instead.

## Part F. Close the Azure hostname

Only start when every rider's latest attempt is proven, and every desktop and
phone works through the new names.

1. Check that the checked-in Cloudflare ranges are current.

   ```sh
   .venv/bin/python scripts/check_cloudflare_ips.py
   ```

2. In `infra/azure/main.local.bicepparam`, change one line:

   ```bicep
   param restrictIngressToCloudflare = true
   ```

3. Deploy. The script checks the running version through
   `cloud.wattracker.com`, because the Azure hostname no longer answers. The
   last line must be `cloud deployment completed`, as in Part B step 5.

   ```sh
   .venv/bin/python scripts/deploy_cloud.py infra/azure/main.local.bicepparam --resource-group "$RESOURCE_GROUP" --always-deploy
   ```

4. The Azure hostname is closed. Expect `403` from both.

   ```sh
   export READ_FQDN="$(az containerapp show --name wattracker-read --resource-group "$RESOURCE_GROUP" --query properties.configuration.ingress.fqdn --output tsv)"
   ```

   ```sh
   export SYNC_FQDN="$(az containerapp show --name wattracker-sync --resource-group "$RESOURCE_GROUP" --query properties.configuration.ingress.fqdn --output tsv)"
   ```

   ```sh
   curl -sS -o /dev/null -w '%{http_code}\n' "https://$READ_FQDN/api/v1/context"
   ```

   ```sh
   curl -sS -o /dev/null -w '%{http_code}\n' "https://$SYNC_FQDN/api/v1/sync/status"
   ```

5. A forged Cloudflare address does not open it. Expect `403`. If this prints
   `404`, the lock can be bypassed. Do not post that publicly: record it in a
   draft advisory on GitHub, under **Security > Advisories**.

   ```sh
   curl -sS -o /dev/null -w '%{http_code}\n' -H 'X-Forwarded-For: 173.245.48.1' "https://$READ_FQDN/api/v1/context"
   ```

6. Repeat Part D steps 3 to 6. Then select **Sync now** on the desktop and pull
   to refresh on a phone.

### Does a refused request still wake Azure?

Microsoft does not say whether a request refused by an IP rule starts a replica
or counts as a billed request. This shows the first part.

1. Leave the phones and desktops alone for ten minutes. Repeat until this
   prints `0`.

   ```sh
   az containerapp replica list --name wattracker-read --resource-group "$RESOURCE_GROUP" --query 'length(@)' --output tsv
   ```

2. Send 20 refused requests.

   ```sh
   for i in {1..20}; do curl -sS -o /dev/null -w '%{http_code} ' "https://$READ_FQDN/api/v1/context"; done
   ```

3. Run the command from step 1 again right away, and once a minute for three
   minutes. Still `0` means a refused request costs no compute. `1` means it
   does, and the lock then protects the app but not the bill.

For billing, look at the app's **Metrics > Requests** in the Azure portal for
the same minutes. If the 20 requests appear there, assume they count toward the
2 million free requests a month.

## Undo

- **Part F.** Set `restrictIngressToCloudflare = false` and deploy again with
  the same command. The template then sends an empty rule list, which opens the
  Azure hostname. The custom names keep working.
- **A Cloudflare rule.** Turn that rule off in the dashboard. It takes effect in
  seconds. If the custom rule blocks something real, turning it off is safe.
- **Cloudflare itself is down.** Wait. Desktops keep their data and catch up by
  themselves when it returns, and phones keep showing saved data. **Do not
  enroll desktops again:** they would be given `sync.wattracker.com` again and
  still could not upload. Undoing Part F during an outage helps only the
  operator CLI. To leave Cloudflare for good, use **Everything** below.

  If you do undo it, point this terminal at the Azure hostname **first**. The
  deployment script and the operator CLI both use this address, and
  `cloud.wattracker.com` is down:

  ```sh
  export WATTRACKER_CLOUD_READ_ENDPOINT="https://$(az containerapp show --name wattracker-read --resource-group "$RESOURCE_GROUP" --query properties.configuration.ingress.fqdn --output tsv)"
  ```

  Then set `restrictIngressToCloudflare = false`, deploy with the same command
  as Part F, and check:

  ```sh
  .venv/bin/python -m wattracker.cloud.admin version
  ```

  When Cloudflare is back, repeat Part D step 8 and Part F.
- **The deployment script refuses to run and this cannot wait.** It stops when it
  cannot match the images with a published build, even if you only want to change
  the lock or the ranges. Deploy without it:
  1. Use an up-to-date, clean `main`. The first command must print nothing and
     the second must succeed.

     ```sh
     git status --short
     ```

     ```sh
     git switch main && git pull --ff-only
     ```

     This must print `current`. If not, `main` here has commits that GitHub does
     not:

     ```sh
     git fetch origin && git diff --quiet origin/main && echo current
     ```

  2. Make the change in `infra/azure/main.local.bicepparam`. Then check that the
     file names the images Azure runs now. After a failed deployment it can hold
     older ones, and deploying it would bring them back. This only reads:

     ```sh
     .venv/bin/python scripts/check_running_images.py infra/azure/main.local.bicepparam --resource-group "$RESOURCE_GROUP"
     ```

     The last line must be `match`. **If the last line is anything else, stop.**
     Do not do steps 4 and 5.
     - `the parameter file names another image than Azure runs`: it prints what
       each app runs. If both lines show the same image, put it in `readImage`
       and `syncImage`.
     - `the two apps run different images`, or `readImage and syncImage must be
       the same image reference`: go to
       [The two apps run different images](#the-two-apps-run-different-images).
     - Anything else: fix what it names.

     Run this check again after every edit of the file, until it prints `match`.
  3. The file reads `WATTRACKER_CLOUD_SERVER_SECRET` and
     `WATTRACKER_OPERATOR_TOKEN` from this terminal, as the script does. In a new
     window, repeat [Before you start](#before-you-start) until it prints
     `ready`. Never put them in a command.
  4. Validate. Go on only if this prints `Succeeded`.

     ```sh
     az deployment group validate --resource-group "$RESOURCE_GROUP" --parameters infra/azure/main.local.bicepparam --query properties.provisioningState --output tsv
     ```

  5. Deploy. This must also print `Succeeded`.

     ```sh
     az deployment group create --name wattracker-cloud --resource-group "$RESOURCE_GROUP" --parameters infra/azure/main.local.bicepparam --query properties.provisioningState --output tsv
     ```

  6. Run the check from step 2 once more. It must still print `match`. Then check
     the result: Part F step 4 for the lock (`404` and `401` mean it is
     off), or [Keeping it working](#keeping-it-working) for the ranges. Use the
     script again next time.
- **Everything.** Do this in order. Phones must stop using the names before the
  names are removed.
  1. Point this terminal at the Azure hostname with the `export` command above,
     then undo Part F if you did it. The operator commands below use this address,
     so set it again in any new window.
  2. [Check for room](disaster-recovery.md#check-for-room-first) again, for every
     rider who enrolled, or tried to, since you started this guide, also those who
     joined later. The rows that Part E added count, also the revoked ones. Until
     step 6, send no invitation. **If there is no room, do step 3 and then stop.**
     Later steps would leave desktops with no way back. The custom names still work,
     or will again when Cloudflare is back if it is down. To lock the Azure hostname
     again, repeat Part D step 8 and Part F then.

     A rider with no attempt since then, or only one that changed nothing under
     [Rule 2](disaster-recovery.md#rule-2), still uses the Azure hostnames. Do not
     count them or enroll them again, and leave their handle and their phones'
     pairings alone.
  3. **Is any phone or computer lost or stolen, or should a phone lose access?** Ask
     every rider. Follow
     [Lost or stolen phone](disaster-recovery.md#lost-or-stolen-phone) **now**, and
     finish its checks before you go on. After step 5, a desktop that moved cannot
     revoke a phone or generate a pairing code until it is enrolled again.
     - If this cuts off a desktop you keep, enroll it again in step 6, not now. If
       step 2 did not count it, count again with it. If there is no room now, stop
       after this step.
     - **If you must stop after this step,** enroll that desktop once Cloudflare
       works, if there is room for it. First repeat Part D step 8, then follow Part E
       steps 4 and 5, with `https://cloud.wattracker.com` as the read endpoint. If
       there is no room for it, leave it disconnected.
     - **If Cloudflare is down,** the desktops that moved cannot do either of these
       already. Use the part for the **Owner** there. A desktop that moved and cannot
       generate a code does not show that you revoked the wrong handle. Check its
       rider when Cloudflare is back, or once they are proven in step 6. Until then,
       revoke only a handle that
       [Rule 3](disaster-recovery.md#rule-3) allows, and otherwise
       [contain it](disaster-recovery.md#contain-a-missing-device).
  4. Set the iOS and Android release host secrets back to the Azure hostname,
     ship new builds, and install them on every phone. Change
     `Production.local.xcconfig` back too, if you have it.
  5. Set `readCustomDomain`, `syncCustomDomain` and
     `customDomainCertificateName` to `''`, and deploy with the same command as
     Part F. Uploads from the desktops that moved now wait in the queue.
  6. Enroll each rider from steps 2 and 3 again, one at a time, exactly as in
     Part E step 4: the fresh check for room before the first invitation, the
     report straight away, and proof before you go on. Only the read endpoint
     differs: use the Azure address that `invite` prints. When a rider is proven,
     remove and pair their phones again, as in Part E step 5.

     Until a desktop that moved is enrolled again, it cannot generate a pairing
     code. That does not mean that it was wrongly revoked. If one of its phones goes
     missing now, only the owner can cut it off.

     **No room left for the riders still to enroll?** Send no more invitations. Once
     Cloudflare works, put the three values from step 5 back as in Part B step 4,
     with `restrictIngressToCloudflare = false`, and deploy again. The DNS records
     and the certificate are still there, so the desktops that are not enrolled again
     work through the custom names as before, except one that you cut off in step 3.
     Then stop here: leave the Azure
     hostname open, because the others use it. Do not do Part F or steps 7 to 9.
  7. Revoke the replaced installations only when **every** rider from steps 2 and 3
     whom you keep is enrolled again and proven. Before that, the check after revoking
     fails for desktops that you did not revoke, so revoke nothing here until then.
     Leaving old handles does not hold up step 8. When they are, do it as in Part E step 6, with
     **all** its conditions and checks again. The handle a rider replaced is now the
     one you proved when that same account on that computer last enrolled, in Part E
     or later. The list you saved before the move does not have it. If a handle does
     not pass, leave it alone and go on.
  8. When every desktop and phone works through the Azure hostname, delete the DNS
     records and the Cloudflare rules. If your shell sets
     `WATTRACKER_CLOUD_READ_ENDPOINT`, change it back.
  9. Delete the certificate from Azure, then revoke it in Cloudflare under
     **SSL/TLS > Origin Server**.

     ```sh
     az containerapp env certificate delete --name wattracker-aca-env --resource-group "$RESOURCE_GROUP" --certificate wattracker-cloudflare-origin
     ```

### The two apps run different images

A deployment that stopped halfway can leave a new image on one app and an old
one on the other. Do not copy one app's image to the other: neither is known to
be good. Do not use the emergency steps above until both apps run one published
build again. Choose that build yourself and deploy it to both.

1. Make sure that no deployment is still going. Continue when this no longer says
   `Running`.

   ```sh
   az deployment group show --name wattracker-cloud --resource-group "$RESOURCE_GROUP" --query properties.provisioningState --output tsv
   ```

2. Find the newest published build. Open that run on GitHub's **Actions** page.
   Its **Summary** shows the full image, ending in `@sha256:` and 64 characters.
   Note the commit too.

   ```sh
   /opt/homebrew/bin/gh run list --workflow cloud-publish.yml --branch main --status success --limit 1 --json headSha,url
   ```

   ```sh
   export IMAGE_REF='TODO_FULL_IMAGE_FROM_THE_SUMMARY'
   ```

3. Check that this repository published it. This must end without an error. If
   `cosign` is missing, install it as in [Before you start](#before-you-start).

   ```sh
   cosign verify --certificate-identity-regexp '^https://github\.com/poopaskoopa/wattracker/\.github/workflows/cloud-publish\.yml@refs/heads/main$' --certificate-oidc-issuer 'https://token.actions.githubusercontent.com' "$IMAGE_REF"
   ```

4. Put that image in both `readImage` and `syncImage`. Then check that it was
   built from the commit you noted. If GitHub is down and this cannot run, wait
   for it: an image you cannot check is not worth deploying.

   ```sh
   .venv/bin/python scripts/check_cloud_image_drift.py infra/azure/main.local.bicepparam --deployment-commit TODO_COMMIT_FROM_STEP_2
   ```

5. Deploy to both apps. The secrets must be set in this window, as in
   [Before you start](#before-you-start). Each command must print `Succeeded`
   before you go on.

   ```sh
   az deployment group validate --resource-group "$RESOURCE_GROUP" --parameters infra/azure/main.local.bicepparam --query properties.provisioningState --output tsv
   ```

   ```sh
   az deployment group create --name wattracker-cloud --resource-group "$RESOURCE_GROUP" --parameters infra/azure/main.local.bicepparam --query properties.provisioningState --output tsv
   ```

6. Both apps must now be set to that image. This must print `match`:

   ```sh
   .venv/bin/python scripts/check_running_images.py infra/azure/main.local.bicepparam --resource-group "$RESOURCE_GROUP"
   ```

7. Both must run it. Each command must show the commit from step 2. If the lock is
   off and the custom names do not work, use `https://` and the Azure hostnames of
   `wattracker-read` and `wattracker-sync` from Part D step 1.

   ```sh
   .venv/bin/python -m wattracker.cloud.admin version --endpoint https://cloud.wattracker.com
   ```

   ```sh
   .venv/bin/python -m wattracker.cloud.admin version --endpoint https://sync.wattracker.com
   ```

Only then go back to `scripts/deploy_cloud.py`.

## What an error means

| You see | Where it comes from | Do this |
|---|---|---|
| `403` and `RBAC: access denied` | Azure refused the address | You used the Azure hostname, or a Cloudflare range is missing: run `scripts/check_cloudflare_ips.py` |
| `403` and `error code: 1010` | Browser Integrity Check | Part C step 2 |
| `403` with a "Just a moment" page | A Cloudflare challenge | Part C steps 1 and 2 |
| `403` with a Cloudflare block page | The custom rule | Check the path against Part C step 4; **Security > Analytics** names the rule |
| `429` and `error code: 1015` | The rate limit | Wait 10 seconds; raise the limit if it was you |
| `525` or `526` | The certificate or the binding | Part B step 6, and the expiry from Part A step 9 |
| `522` or `524` | Azure did not answer in time | Try again; it may have been starting |
| `503` and `public API unavailable`, or a JSON `403` saying `disabled` | The budget kill switch | [DEPLOY.md](../infra/azure/DEPLOY.md), section 4 |

Phones treat 403, 429 and 5xx as "try later" and keep showing saved data. Only
repeated 404 answers unpair a phone, and neither Cloudflare nor the lock sends
one.

## Keeping it working

- `.github/workflows/cloudflare-ip-drift.yml` compares
  `infra/azure/cloudflare-ipv4.json` with Cloudflare's published list every day
  and fails if they differ. Treat that as urgent: update the file, merge once
  **check-ranges** is green, and deploy with `--always-deploy`.
- A green check covers the file, not Azure. After deploying new ranges with the
  lock on, confirm that Azure has them. Both must print `match`.

  ```sh
  diff <(az containerapp show --name wattracker-read --resource-group "$RESOURCE_GROUP" --query "properties.configuration.ingress.ipSecurityRestrictions[].ipAddressRange" --output tsv | sort) <(grep -oE '[0-9.]+/[0-9]+' infra/azure/cloudflare-ipv4.json | sort) && echo match
  ```

  ```sh
  diff <(az containerapp show --name wattracker-sync --resource-group "$RESOURCE_GROUP" --query "properties.configuration.ingress.ipSecurityRestrictions[].ipAddressRange" --output tsv | sort) <(grep -oE '[0-9.]+/[0-9]+' infra/azure/cloudflare-ipv4.json | sort) && echo match
  ```

- GitHub turns this workflow off, including the pull request check, after 60 days
  without activity in the repository. If that happens, turn it on again under
  **Actions > Cloudflare IP drift**.
- To renew the certificate, repeat Part A with a new `--certificate-name`, change
  `customDomainCertificateName`, and deploy. Delete the old certificate after.
- Do not change custom domains or IP rules with `az` or in the portal. The next
  deployment overwrites them with what the parameter file says.

## What this does not stop

- **Someone who targets the API on purpose.** The paths are public in this
  repository. One request to a valid path every few minutes, from one address,
  still keeps an app awake through Cloudflare. The rate limit caps a flood from
  one address; it does not stop a slow drip or many addresses at once.
- **The bill.** Compute has a ceiling: each app is capped at one replica, so at
  most both run all month, about 1.3 million vCPU-seconds each, against 180,000
  free ones they share. Requests have none: Azure also charges for every request
  past 2 million a month. One address staying just under the rate limit can send
  about 78 million. The $10 budget alarm switches the API off inside the app, but
  requests can still wake it to hear "unavailable", and they still count.
- **Other Cloudflare customers.** They can reach the Azure hostname from the same
  shared addresses, past these rules and the rate limit. The lock shows that a
  request came through Cloudflare, not that it came through your domain. Older
  app builds contain the hostname, so treat it as known. It gives no access to
  data.
- **Cloudflare can read the traffic.** It decrypts and re-encrypts every
  request, including ride data, pairing codes and the operator token. Request
  signing stops changes to signed requests, not reading.
- **Unknown billing for refused requests.** See the test above.

Data access does not depend on any of this. It is still by invitation, and the
app checks every request itself.

Not included, worth considering later: having the 100% budget action disable
ingress in Azure, which would stop the wake-ups, and throttling unauthenticated
requests inside the app.

## Limits compared with the apps

| | Cloudflare | WatTracker |
|---|---|---|
| Request body | 100 MB (Free) | 8 MB enforced by the app |
| Time to answer | 125 s, then `524` | Desktop 30 s to read, 90 s to upload; phones 60 s idle, 120 s total |
| Redirects | None from these rules | Desktop, operator CLI and Android refuse them; iOS would follow one, so add no redirect rule for these names |
| CORS | Not changed | `allowedOrigin` names the web app, not the API, so it stays the same |

The budget Function writes to storage and never calls the apps, and Container
Apps health probes run inside the environment, so the lock affects neither.
`scripts/migrate_budget_hook.py` probes through the custom domain once the lock
is on.

Sources, read 2026-12-24:
[IP restrictions](https://learn.microsoft.com/en-us/azure/container-apps/ip-restrictions),
[own certificates](https://learn.microsoft.com/en-us/azure/container-apps/custom-domains-certificates),
[billing](https://learn.microsoft.com/en-us/azure/container-apps/billing),
[Origin CA](https://developers.cloudflare.com/ssl/origin-configuration/origin-ca/),
[Full (strict)](https://developers.cloudflare.com/ssl/origin-configuration/ssl-modes/full-strict/),
[custom rules](https://developers.cloudflare.com/waf/custom-rules/),
[rate limiting](https://developers.cloudflare.com/waf/rate-limiting-rules/),
[Bot Fight Mode](https://developers.cloudflare.com/bots/get-started/bot-fight-mode/),
[Browser Integrity Check](https://developers.cloudflare.com/waf/tools/browser-integrity-check/),
[connection limits](https://developers.cloudflare.com/fundamentals/reference/connection-limits/).
