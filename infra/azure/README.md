# Azure cloud-sync contract

For the full end-to-end, phased (unverified) deployment procedure, see
[DEPLOY.md](DEPLOY.md).

From the repository root, build the cloud runtime image with the cloud
dependency extra enabled:

```sh
docker buildx build --platform linux/amd64 --load \
  --build-arg WATTRACKER_CLOUD_COMMIT="$(git rev-parse HEAD)" \
  -f Dockerfile.cloud -t wattracker-cloud .
```

This Bicep is a review skeleton, not a zero-cost guarantee. Azure billing can
include egress, logs, storage transactions, Functions invocations, and quota
overages; budgets are alerts and the webhook is a durable safety action, not a
provider-enforced spend cap. Review the tenant-specific image, origin, identity,
and billing values before production. The gateway decision and its pricing
assumptions are recorded in [`docs/azure-gateway-decision.md`](../../docs/azure-gateway-decision.md).

## Current topology

- The Container Apps environment is VNet-integrated but public, and both apps
  expose HTTPS ingress with `allowInsecure: false`. By default there is no
  APIM, Front Door, custom certificate, or public reverse-proxy dependency.
- Optionally, both apps sit behind Cloudflare and refuse every other address:
  `readCustomDomain`, `syncCustomDomain`, `customDomainCertificateName` and
  `restrictIngressToCloudflare`. The allowed ranges are `cloudflare-ipv4.json`.
  Cloudflare is a traffic filter, not an authentication boundary. Follow
  [`docs/cloudflare-front-door.md`](../../docs/cloudflare-front-door.md); its
  order avoids locking clients out.
- The app is the authentication boundary. Enrollment uses the operator token
  and one-time invitation; reads use reader contexts or paired-device
  credentials; writes use server-issued writer credentials and signed request
  envelopes. `X-Verified-Entra-Subject` and `X-Gateway-Request-Proof` are not
  production trust inputs.
- The VNet has dedicated ACA and Flex budget-hook subnets, each using the
  `Microsoft.Storage` service endpoint. Storage keeps its public endpoint
  enabled because service endpoints use it, but its firewall is deny by
  default and allows only those two virtual-network rules.
- Storage uses managed identity and Azure RBAC only. Shared keys, anonymous
  blobs, TLS below 1.2, private endpoints, and private DNS are not part of this
  profile. The read identity, sync identity, and budget-hook identity have
  separate least-privilege roles. Only the read-plane expired-row sweep can
  delete table entities, and that grant is scoped to `CloudAuth`; no role
  grants blob deletion.

## Budget hook deployment contract

Provision the external Azure Functions Flex Consumption app before applying
this template. Confirm that `eastus2` is supported with
`az functionapp list-flexconsumption-locations`. Create or recreate the app
with VNet integration on `wattracker-vnet` / `budget-hook-flex`
(`10.42.2.0/27`), delegated to `Microsoft.App/environments` and configured
with the `Microsoft.Storage` service endpoint. The ACA subnet cannot be shared
with the Flex app. Stage and deploy `infra/azure/budget-hook` with a
system-assigned managed identity and these settings; see [Azure Functions networking
options](https://learn.microsoft.com/en-us/azure/azure-functions/functions-networking-options):

```sh
python scripts/package_budget_hook.py
cd build/azure-budget-hook
func azure functionapp publish APP_NAME
```

The staging command copies the repository's cloud package into the Function
project and refuses to overwrite an existing output directory. For a
redeploy, remove only the generated staging directory before restaging:

```sh
rm -rf -- build/azure-budget-hook
python scripts/package_budget_hook.py
cd build/azure-budget-hook
func azure functionapp publish APP_NAME
```

A raw publish from `infra/azure/budget-hook` cannot resolve a parent checkout,
and the Function project intentionally has no editable parent requirement.

- `WATTRACKER_STORAGE_ACCOUNT_NAME`: the storage account name.
- `WATTRACKER_BUDGET_HOOK_TOKEN`: a separate app-level token for the
  non-Functions test/operator seam; it is not the Azure Function key.

Pass the Function identity's object ID as `budgetHookPrincipalId`. Bicep injects
each Container App's user-assigned `AZURE_CLIENT_ID`; the budget Function uses
its system-assigned identity by default. Pass its resource name as
`budgetHookFunctionAppName` and its hostname (without a scheme, path, or query
string) as `budgetHookHost`. Bicep resolves the existing Function App's default
host key with `listKeys` at deployment time, constructs the two HTTPS
route-specific URLs, and appends the `code` query parameter. The deployment
principal therefore needs permission to list host keys for that Function App;
the key is never passed as a Bicep parameter. Rotate it with the Function
deployment and redeploy this template. The Storage firewall admits the Flex
subnet through a virtual-network rule, alongside the ACA subnet, while its
`bypass` remains `None`. There is no Function outbound-IP parameter or
other Function-specific admission; the firewall relies only on the two subnet
rules.
Recreating the old Y1 app changes its principal ID, host, and host key; re-read
those values before deploying the main template.
The fixed routes are:

Set `budgetStartDate` to the first day of the current budget period and
`budgetEndDate` to its end date explicitly on every deployment. These are
required parameters so a redeploy cannot silently reuse an obsolete period or
reset the budget window to the date the template was authored.

- `/budget/disable-writes`: at the 80% alert, persistently disables
  writes and leaves reads enabled, with reason `budget 80%`.
- `/budget/disable-public-api`: at the 100% alert, persistently
  disables the public API and writes, with reason `budget 100%`.
- `/budget/clear`: operator recovery; requires the Function host key and
  the `X-Wattracker-Budget-Token` app-level header and restores both levels.

The hook runs outside Container Apps so it remains callable when the public
API is disabled or scaled to zero. Its managed identity can read and upsert
only the durable kill-switch row in `CloudControl`; clearing the switch is an
explicit operator action that writes both levels enabled.

## Review checklist

- [ ] Images are signed and the cloud runtime imports successfully.
- [ ] Both Container Apps have external HTTPS ingress and application-level
      credentials/signature checks; no gateway headers are trusted.
- [ ] Storage firewall rules contain only the ACA and dedicated Flex budget-hook
      subnets; shared-key and anonymous-blob access remain disabled.
- [ ] The recreated Flex Function's managed identity object ID is passed to
      Bicep, and both callback URLs use its current default host key resolved
      by Bicep.
- [ ] A non-production budget drill confirms the 80% and 100% routes persist in
      `CloudControl`, survive an app restart, and are cleared explicitly.
