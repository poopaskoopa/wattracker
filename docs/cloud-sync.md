# Cloud sync operations contract

## Boundary and identities

The selected deployment has no managed API gateway. The read and sync
Container Apps expose public HTTPS ingress, while the application enforces
server-issued credentials, signed request envelopes, durable quotas, and the
durable kill switch. Registration is not open: an operator creates the first
enrollment for a rider and issues a short-lived one-time invitation. Every
device added afterwards is paired by the rider's desktop with a one-time code
and no operator credentials — see the pairing section below. Tokens are
revocable and never logged. The gateway decision and pricing evidence are in
[`docs/azure-gateway-decision.md`](azure-gateway-decision.md).

The Container Apps environment remains VNet-integrated but is public so
clients can reach it directly. Storage uses the `Microsoft.Storage` service
endpoint from both the ACA subnet and the external Flex budget Function's
dedicated `budget-hook-flex` subnet (`10.42.2.0/27`), with a deny-by-default
firewall. Shared keys, anonymous blobs, private endpoints, and private DNS are
not used. The storage firewall admits only those two virtual-network rules.
Managed identities and Azure RBAC remain required. Production deployment
inputs require a high-entropy operator token of at least 32 characters.
Certificate presence and caller-controlled gateway headers are not application
authentication factors.

## Public routes and controls

The published API is HTTPS-only and application-authenticated. The versioned
contract is:

| Route | Plane | Authentication | Capability |
|---|---|---|---|
| `GET /api/v1/admin/version` | read and sync | operator token + configured gateway proof | report baked-in image commit |
| `POST /api/v1/enrollment/start` | read | operator token + conditional attested subject | — |
| `POST /api/v1/enrollment/complete` | read | one-time invitation + writer public key + conditional attested subject | — |
| `POST /api/v1/context/refresh` | read | signed device credential + conditional attested subject | `read` |
| `POST /api/v1/devices/pairing-codes` | read | server-issued writer credential + signed request + conditional attested subject | `write` |
| `POST /api/v1/devices/pair` | read | one-time pairing code | — |
| `GET /api/v1/devices` | read | signed writer-or-device request + conditional attested subject | `read` |
| `POST /api/v1/devices/{credential_id}/revoke` | read | signed writer-or-device request + conditional attested subject | `read` |
| `POST /api/v1/devices/{credential_id}/capabilities` | read | signed desktop writer only + conditional attested subject | `write` |
| `GET /api/v1/context` | read | reader context + conditional attested subject | — |
| `GET /api/v1/context/calendar` | read | reader context | — |
| `GET /api/v1/context/activities` | read | reader context | — |
| `GET /api/v1/context/activities/{id}` | read | reader context | — |
| `GET /api/v1/context/races` | read | reader context | — |
| `GET /api/v1/context/dashboard` | read | reader context | — |
| `GET /api/v1/context/volume` | read | reader context | — |
| `GET /api/v1/context/curve` | read | reader context | — |
| `GET /api/v1/admin/installations` | read | operator token | list writer installations |
| `POST /api/v1/admin/installations/{operator_handle}/revoke` | read | operator token | revoke a writer installation by opaque handle or writer credential id |
| `POST /api/v1/sync/batches` | sync | server-issued writer credential + signed request | `write` |
| `GET /api/v1/sync/status` | sync | server-issued writer credential + signed request | `write` |

### One-time operator bootstrap

Before every invitation, [check that the installation list has
room](disaster-recovery.md#check-for-room-first).

The operator runs `python -m wattracker.cloud.admin invite`. The tool reads
`WATTRACKER_CLOUD_OPERATOR_TOKEN` or the `wattracker.cloud` OS keychain entry
`operator-token`; it never accepts the token as an argument. Set the read
endpoint with `--endpoint` or `WATTRACKER_CLOUD_READ_ENDPOINT`. The legacy
`WATTRACKER_CLOUD_ENDPOINT` remains accepted as the read endpoint for the
other admin commands. `invite` prints the read endpoint alongside the
invitation; the read app supplies the sync endpoint at enrollment. HTTPS is
required, with HTTP allowed only for `localhost`,
`127.0.0.1`, and `::1` when testing against the walking-skeleton server.

`python -m wattracker.cloud.admin version` calls the same operator-authenticated
version route on either plane and prints the running image's full git commit
SHA. The route returns the same neutral `404 {"detail":"not found"}` for a
missing or incorrect operator token, and also requires the configured gateway
proof when one is enabled. A valid request does not read the kill switch,
Azure storage, credentials, or any other backend, so it remains usable while
those dependencies are unavailable. Published images bake the full SHA into
the image at build time; it is not taken from a runtime environment variable.

The admin CLI waits 30 seconds because the Container Apps scale to zero and a
cold start takes about 20 seconds. If the service does not respond within 30
seconds, it reports that it may be scaling up from zero and should be retried;
it does not retry automatically. Other transport failures remain the generic
`cloud admin request failed` message.

When the deployment is restricted to Cloudflare
([cloudflare-front-door.md](cloudflare-front-door.md)), the endpoint must be the
custom domain. The Azure hostname answers `403`, and the CLI says so.

The operator gives the printed, one-time invitation to the rider. The rider
pastes it into the desktop cloud settings with the printed read endpoint. The
desktop enrolls against the read endpoint, stores the HTTPS sync endpoint in
the enrollment response, and sends only `/api/v1/sync/*` requests there. The
sync URL is deployment configuration, not a rider-editable form field. A
migrated installation keeps its old endpoint as the read endpoint and reports
that the sync endpoint is not configured until it is enrolled again. Every
invitation creates a new, empty installation, so enrolling again (after restoring
a database on a new machine, or to leave a persistent `409` stale revision)
republishes that rider's whole snapshot. Phones paired with the old installation
must be paired again. The old installation is not deleted, and its phones keep
read access to it. Once its writer credential has been replaced, the desktop can
no longer list or revoke those phones or wipe that data; only the operator can
revoke the old installation. So before enrolling again, first revoke any phone
that should lose access, then wipe if the data should go. Wiping comes last
because it removes the credential that revoking needs. The wipe form names the
cloud host it will empty and is valid only for the installation that page
showed. After enrolling again or restarting the app, a page that was already
open deletes nothing and asks for a fresh confirmation. A pairing code that has
not expired (15 minutes at most) can still join the old installation after the
desktop has enrolled again. Settings stops showing such a code, but do not use
one from a screenshot or from a page that was already open.

While the credential is being replaced, the desktop forgets both old endpoints,
so that the new credential is not sent to the old deployment. If the desktop app
stops at that point, or the system credential store refuses the change, sync and
every device operation report that enrollment is not complete. If the credential
store was only locked, unlock it and try again: the old installation comes back
when its credential is still there, unless the app was restarted meanwhile.
Otherwise enroll again with a new invitation. A power loss or an operating
system crash is reported the same way: each step is written to disk before the
next one relies on it. If the credential store is already locked when enrollment
starts, it stops there; nothing has changed and the invitation can still be used.

After enrolling, phones are paired by the desktop with the normal pairing flow.
Operators can audit the enrolled writer installations with `list-installations` and revoke one with
`revoke-installation <operator_handle-or-credential-id>`. The list's
`operator_handle` is an opaque durable row-key handle, not the writer
credential id shown by the rider's desktop. Revoke accepts either that handle
or the real writer credential id, and its response always returns the canonical
`operator_handle`. Revoking an installation also revokes
every paired device and outstanding pairing code in that writer's
`(namespace, local_user_scope)`.
If the response uses `installation_id` instead, the deployed image is older;
`readImage`/`syncImage` must be re-pinned to the current digest and redeployed.

A revoke `404` is deliberately opaque and fail-closed: the CLI reports no such
installation without exposing whether the installation, gateway proof, or
backend lookup was responsible. A `503` with `Retry-After` means the service
is busy or unavailable; retry the revoke after the indicated number of
seconds. The CLI validates that value and otherwise prints only a generic
retry-later message. Do not treat the 404 as the old 404-only retry contract;
retrying remains safe and idempotent when a partial cascade needs completion.

### Mobile read context

The dashboard route returns object kinds `profile`, `training_state`,
`load_point`, and `curve`; `volume` returns `volume_week`; and `curve` returns
`curve`. Each route returns an envelope containing `items`, a scope
`revision` to checkpoint (see "Checkpointing" below), and `next_cursor` (or
`null`):

```json
{"items":[{"id":"...","kind":"...","revision":7,"data":{}}],
 "revision":7,"next_cursor":null}
```

The calendar route returns `calendar_day` objects and is also a mobile,
paginated route. Races are embedded in each `calendar_day`; the compatibility
route `/api/v1/context/races` is intentionally empty and does not expose a
standalone race kind.

`?since=N` returns only objects whose object revision is greater than `N`;
delta responses also include matching tombstones (`"deleted":true`), while
full reads omit tombstones. `?limit=` is bounded to 100 and a non-null
`next_cursor` is passed as `?cursor=` for the next page. Cursors are opaque,
deterministic, scope-bound, and bound to the route and `since` value; they
cannot be reused across scopes or to change ordering/filter semantics.

Non-mobile collection routes are bounded to 100 objects. A read containing
more than 100 objects returns `413` with code `collection_too_large` rather
than silently truncating the collection. Mobile routes use the signed cursor
envelope above instead.

**Checkpointing.** The `revision` in the envelope is *pinned when pagination
starts*: the first request of a walk (the one with no `?cursor=`) reads the
scope revision, and every subsequent page of that walk returns the same value,
carried inside the signed cursor. A client checkpoints that `revision` only
after consuming all pages -- and because it is pinned, every page of a walk
reports the identical number, so a client that checkpoints early is merely
redundant rather than wrong.

The pin is what makes the checkpoint safe. Pages are ordered by object id and
a cursor only moves forward, so an object delivered on an early page sorts
*behind* the cursor and no later page can carry it. If a write changed that
object mid-walk, a checkpoint recomputed on the last page would sit *past* the
change while the client never received it -- the object would be silently
dropped from every future delta. Pinning holds the checkpoint at the value
observed before the walk began, so any write that lands during pagination has
a higher revision and is simply re-delivered on the next poll.

The consequence to design the client around is that this feed is
**at-least-once, never at-most-once**: an object may arrive again on a later
poll even though nothing about it changed since the client last saw it.
Applying an object is therefore required to be idempotent -- compare the
per-object `revision` and ignore one that is not newer than the stored copy.
The same property holds inside a single page: the server reads the scope
revision *before* reading the page, so the checkpoint is a floor for that
page, not a claim that the page reflects it.

A cursor must carry its pinned revision. A cursor without that field, or with
a non-integer or negative one, is rejected with `400 invalid cursor` rather
than being given a fresh revision -- silently defaulting it would reintroduce
the drop described above. The field is inside the HMAC-signed payload, so a
client cannot move its own checkpoint by editing it; the scope binding stays
in the signing key, so a cursor still cannot be replayed into another scope.

Every "attested subject" above is conditional on
`CloudConfig.require_verified_subject`, which a deployment may only set while a
gateway actually attests one — see "The subject is an optional binding" below.
`POST /api/v1/devices/pair` is the one route that never requires a subject at
all: the pairing code is the authorization. It may also return `503` while a
scope guard is busy or unavailable; the pairing code remains retryable.

Enrollment and pairing validate device binding, expiry, nonce, and replay state.
Enrollment returns a server-generated writer subscription key; it is an app
credential, not a gateway subscription, and is never copied from a caller.
CORS is limited to the exact configured PWA origin. Durable application quotas
and the kill switch are authoritative; the process-local per-second window is
only a per-replica load shaper. Set the kill switch to return 503 before
emergency maintenance.

## Paired devices, capabilities, and reader-context refresh

A reader context lives 300 seconds. A phone that sleeps past that would
otherwise need a fresh operator-gated enrollment, so a paired device gets a
durable credential of its own and trades it for a new context.

`POST /api/v1/enrollment/complete` optionally accepts `device_public_key` and
`device_signature_algorithm` alongside the writer's `public_key`. When present
it registers a `DeviceCredential` bound to the same server-derived
`(namespace, local_user_scope)` as the writer, and returns
`device_credential`, `device_subscription_key`, `device_signature_algorithm`,
and `device_capabilities`. The device subscription secret is generated by the
server, exactly as the writer's is.

What a credential may do is **data on the credential**, not an assumption in
the code. Devices are issued with `capabilities = {"read"}`; writers carry
`{"read", "write"}`. Every route asserts the capability it needs, and the sync
routes assert `"write"`. Granting a device mobile writes later is a capability
change on the stored record plus the assertion that already exists — no route
infers read-only from the credential's type.

`POST /api/v1/context/refresh` is signed with the device credential using the
same `canonical_request` framing, the same 300-second timestamp-freshness
window, and the same nonce-replay guard as the writer path. Headers are
`X-Device-Credential`, `X-Device-Timestamp`, `X-Device-Nonce`, and
`X-Device-Signature`; the canonical request uses the fixed idempotency key
`context-refresh` and an empty revision, because the request has no body and
no idempotent effect — the nonce is what makes it single-use. A successful
response returns `reader_context`, `expires_in`, and `capabilities`.

Three signature algorithms are supported: `hmac-sha256`, `ed25519`, and
`ecdsa-p256-sha256`. P-256 exists because Apple's Secure Enclave generates
only P-256 keys. **The algorithm is always selected from the stored
credential, never from the request.** P-256 public keys are uncompressed SEC1
points (65 bytes, `0x04` prefix); P-256 signatures are raw `r || s` presented
as exactly 128 lowercase hexadecimal characters. DER is rejected on shape:
there is no ASN.1 parser at this trust boundary. An Ed25519 signature is also
128 hexadecimal characters, so length distinguishes nothing and only the
stored algorithm separates the two.

Every refresh authentication rejection — unknown device, revoked device, bad
signature, stale timestamp, replayed nonce, subject mismatch, missing
capability — returns the same 404 body and headers as an unknown reader
context. A disabled or unreadable public API is different: device refresh,
reader-context data routes, and device revocation answer 503 with
`Retry-After: 300` before credentials or contexts are resolved, so a deliberate
shutdown cannot be mistaken for revocation. Other writer-authenticated routes
keep their 403 refusal, while enrollment and pairing redemption keep their
404 response.

Both 503s carry the same body, `{"detail": "public API unavailable"}`, and the
same retry window. The check runs ahead of authentication, so an anonymous
caller reads these bodies: a deliberate shutdown and an unreadable kill state
must not be told apart from the internet, because the second would advertise a
failing security backend. The window matches the iOS client's own backoff
ceiling, since the client honours a server-supplied `Retry-After` exactly, with
no growth and no jitter — a shorter one would pin every paired phone to a
permanent poll against a deployment switched off to stop it spending. No client
change was needed for any of this: the iOS session already classified 503 as
throttling rather than as a revoked credential, and still does.

A fault in the credential, context, enrollment, pairing or replay storage gives
that same 503 on every route, enrollment and pairing included, and so does a
scope guard held by another process, or a process with no room for another
reader context. A context refresh in particular answers 503 and not 404,
because two 404s make a phone remove itself. The container log names the error
type.

So does an outage of the object store, on every read, edit and sync route. It is
never an empty list, a missing ride or a 409. The one exception is a blob that is
missing although its row exists, because asking again would not find it.

The write behind a 503 may still have committed. Repeating it with a new nonce
is safe, but a pairing code or invitation may already be spent, and then the
repeat answers 404 and a new one is needed.

The SDK also repeats a write itself after Azure answers 5xx, and if the first
copy had committed, the repeat conflicts with it. Each row therefore carries a
random `Attempt` value from its last write, and a conflict is read back: only
the call that wrote that value treats the write as its own. A row without the
value, from an older version, is always somebody else's. A missing table counts
as a fault, not as a missing row. A wipe that fails after it started answers 503
without `Retry-After`, because the writer credential is deleted first.

A batch and a wipe hold a 60-second lease on their scope and renew it between
storage calls. Before each write, a lease with less than 45 seconds left is
renewed, and if that fails the writer stops. The storage clients' timeouts and
retries are limited to fit in those 45 seconds. That makes a write that lands
after the lease has ended unlikely, not impossible.

A batch that lost its lease answers 503, and sending the same batch again
finishes it. A batch that meets somebody else's lease also answers 503. Both say
`Retry-After: 60`, which outlasts a lease left by a process that died. Once a
batch is committed, failing to release the lease is only logged.

A batch looks its writer up again before it is charged, and once more after it
got the lease and before its first write. A writer that was revoked or removed
since the request began, or has lost the scope or the `write` capability, gets
the usual 401. A lookup that fails is a 503. An edit looks its phone up again the
same way, right after it is queued, and pairing looks up its writer. Nothing but
enrollment, pairing and a submitted edit creates a credential or queue row.

A wipe cannot be sent again, so after a lost lease or a storage outage its purge
carries on with what is left. It gives up after 65 seconds without deleting
anything. It also breaks a lease it meets, so a sync that is still running stops
at its next renewal instead of keeping the purge out. A purge that gave up is
logged as `cloud scope wipe stopped part-way`, and an operator has to finish it.

The desktop waits at least as long as the `Retry-After` of a 429 or 503 before it
sends the batch again, up to an hour. A new ride is still tried at once. The
pull of phone edits waits as well, up to an hour after a 503 and a day after a
429.

Because refresh consumes replay nonces, the read plane now claims them
durably. It writes those claims to the `CloudAuth` table its managed identity
already writes; it still never touches `CloudReplay`, for which it holds no
role. Revocation of a device is reachable over HTTP — see "Revoking a lost
device" below. Writer and reader revocation remain library-only.

Both Container Apps use `minReplicas=0` and `maxReplicas=1`; cold starts and
single-instance throughput are accepted operational tradeoffs.

## Pairing a second device, and the same-namespace-per-rider rule

**Rule: one rider, one namespace.** Every device a rider pairs — the desktop,
the iPhone, the iPad — reads and writes the same
`(namespace, local_user_scope)` pair. A namespace is
`HMAC(server_secret, installation_id)` and an `installation_id` is minted once,
at the desktop's operator-gated enrollment. Nothing after that mints another
one. A second device does not enroll; it *pairs into* the namespace the
desktop already owns. This is what stops the iPad opening an empty account,
which is exactly what a second `enrollment/start` used to produce.

The rider's desktop install is the identity authority. Operator credentials
bootstrap the *first* install and are never needed again.

```
operator token ──► enrollment, once ──► installation_id ──► namespace
                                                              │
desktop, holding a writer credential bound to (namespace, scope)
   │
   ├─► POST /api/v1/devices/pairing-codes
   │      signed with the writer key; no request field names a namespace
   │   ◄── ABCD-EFGH-JKMN   single use, <= 900 s   shown on screen or as a QR
   │
   │   (the rider carries the code to the phone)
   ▼
phone, holding no credential at all
   │
   └─► POST /api/v1/devices/pair  { code, public_key }
       ◄── device credential + its own subscription key + reader context,
           in the SAME namespace and scope as the desktop
```

### Minting

`POST /api/v1/devices/pairing-codes` takes the writer's ordinary signed
envelope — `X-Writer-Credential`, `-Timestamp`, `-Nonce`,
`-Idempotency-Key`, `-Revision`, `-Signature` over the same
`canonical_request` framing, the same 300-second freshness window, and the
same nonce-replay claim. The idempotency key is the fixed string
`device-pairing-code` and the revision is `0`, because there is nothing here
for a caller to choose.

The code is bound to the `(namespace, local_user_scope)` **of the
authenticated credential**. No request field names a namespace, a scope, an
installation, or an account; a caller can only ever mint into the account it
already controls.

Minting stays strict, and it can afford to: a writer-signed request is real
authentication that borrows nothing from a gateway. Where a gateway attests a
subject, the mint route requires it, matches it against the subject bound into
the writer at enrollment, and the code inherits it. Where none is attested the
header is not read and the code binds no subject.

Capability is `write`. Pairing authority *is* installation authority, and a
read-only paired device therefore cannot mint codes for further devices.
Both routes live on the **read plane**: minting persists a record in
`CloudAuth`, and only the read plane's managed identity may write that table.

### Redeeming

`POST /api/v1/devices/pair` takes `{code, public_key}` and an optional
`signature_algorithm` (`ed25519` or `ecdsa-p256-sha256`; a device keeps its
private half in hardware, so a symmetric algorithm is refused). It returns
`device_credential`, `device_subscription_key`, `device_signature_algorithm`,
`device_capabilities`, `signing_namespace`, an initial `reader_context`, and
`expires_in`.

**The device never chooses its namespace or scope.** Both come from the
code's binding, the same way `SyncBatch.from_wire` parses and discards a
client-supplied `installation_id`. A `namespace`, `local_user_scope`,
`installation_id` or `capabilities` field in the pair body is simply not
read. Devices are issued `capabilities = {"read"}` here, as at enrollment.

The public key is fully validated — encoding, length, and the on-curve proof
— *before* the single-use code is spent, so a rejected key never strands a
rider holding a burnt code and no device.

Every code failure — unknown, malformed, expired, already consumed, or
(where a subject is attested) redeemed by the wrong one — returns the identical
404 body and headers as an unknown reader context. A subject mismatch
deliberately does not spend the code: a rider redeeming on the wrong account
should not lose it, and the response says nothing either way. A 400 is
reachable only for a request malformed independently of the code, which reveals
nothing because the wire format is public.

A cross-namespace read is a 404, never a 403: a 403 would confirm that an
object exists somewhere.

### The subject is an optional binding, never the authorization

`POST /api/v1/devices/pair` deliberately does **not** require a verified
subject. Demanding one would mean the rider signing in to an identity provider
on the phone before pairing, which is the thing the code exists to avoid — the
whole point is that there is no password in the cloud and no IdP on the device,
just a code read off the desktop. It is the same shape as pairing a TV app.

A subject header is also worth exactly as much as the gateway that overwrites
it. With a gateway in front, it is attested. Without one it is whatever the
caller typed, and the gateway proof secret degrades into a static shared
secret. So:

- `CloudConfig.require_verified_subject` declares whether this deployment has
  an issuer. When it is false **no route reads the header at all** — reading a
  header nobody vouches for is worse than not having one, because it looks
  like a check.
- `CloudConfig.gateway_attests_subject` is true only when the proof is both
  required and configured.
- `CloudState.create(..., require_persistent_security=True)` — which is how
  the container entrypoint builds the app — **refuses to boot** when a
  deployment claims `require_verified_subject` while no gateway attests one.
  Removing the gateway is therefore a deliberate configuration change, not a
  silent downgrade of every subject check in the app.

Where a subject *is* attested it is applied as an additional binding on top of
the code, never instead of it: the mint route requires it and matches it
against the subject bound into the writer at enrollment, and the code inherits
it. At redeem, the demand then comes from **the code, not the route** — the
stored record enforces a subject if and only if it carries one, so omitting the
header cannot bypass a binding that exists, and a code that carries no subject
needs no header.

Where nothing is attested, the code binds no subject and the paired device
carries none. That is deliberate rather than incidental: a subject on the
device credential is compared on every later request, so pinning one that
nothing can verify would add no security and would leave a phone unable to read,
holding a string it has no way to obtain.

### Code shape and entropy

The code is 12 symbols of Crockford Base32 shown as `XXXX-XXXX-XXXX`.
Crockford's alphabet is 32 symbols with `I`, `L`, `O` and `U` removed, so
there is no 1/I/l or 0/O confusion; typed input is uppercased, hyphens and
spaces are dropped, and `I`/`L` fold to `1` and `O` to `0`. Generated codes
never contain the folded letters, so folding cannot merge two codes or shrink
the space. `U` is not a legal symbol at all.

Fourteen characters of `A–Z`, `0–9` and `-` are all inside QR alphanumeric
mode, so the code encodes as a version-2 QR at error-correction level H
(25×25 modules) — the smallest practical symbol, scannable from a laptop
screen at arm's length — and stays short enough to type on a phone in
landscape.

The entropy arithmetic, because the number is the control:

| Quantity | Value |
|---|---|
| Alphabet | 32 symbols → 5 bits/symbol |
| Length | 12 symbols → **60 bits** |
| Code space | 2^60 = 1,152,921,504,606,846,976 ≈ 1.15 × 10^18 |
| TTL ceiling | 900 s (default 600 s) |
| Deployment shaping | 100 requests/second pre-auth admission and two backend slots per warm replica; not a global quota |

The selected profile has no provider per-key quota in front of the pairing
route. The 60-bit, single-use code and 900-second ceiling are therefore the
guessing bound; the process-local request window is only load shaping and may
multiply with replicas. A pre-auth global admission window limits anonymous
work on each warm replica, but it is not a durable or deployment-wide rate
policy. A failed guess does not reveal whether a code exists and does not
spend a valid code. Durable application quotas protect authenticated scopes
after a credential or code establishes one. An unauthenticated pairing probe
still performs one bounded credential-table lookup before a rider scope exists;
there is no provider or durable anonymous rate limiter in this deployment.

The TTL ceiling is enforced in `DevicePairingRegistry`, not left to callers,
because the whole argument above is stated against a bounded window.

### Direct public ingress

The selected deployment reaches `/api/v1/devices/*`, enrollment, reads, and
sync directly through the public Container App HTTPS endpoints; the desktop
uses the read app for enrollment, pairing, device management, and context
reads, and uses the sync app only for `/api/v1/sync/*`. There is no gateway
operation inventory to keep in sync. The app's exact-origin CORS middleware
and route-level credentials apply to every route.

`require_verified_subject=False` is explicit in the production runtime.
Enrollment start therefore uses the operator token alone, enrollment complete
uses the one-time invitation and public key, and both routes ignore any
caller-supplied subject header. A subject remains an optional additional
binding only for a separately configured proxy deployment; an invitation bound
to a subject cannot be redeemed when that attestation is absent. Pairing and
refresh continue to work without an identity provider on the device.

## Allowing a phone to edit ride RPE

Newly paired devices still receive only `read`. In desktop Settings, each live
paired device has an **Allow this device to edit rides** toggle. It grants or
withdraws `annotate`; it never grants `write`. The phone learns its current
capabilities on context refresh. This grant prepares the capability required
by the cloud RPE-edit routes; it does not itself add those routes.

`POST /api/v1/devices/{credential_id}/capabilities` accepts exactly
`{"annotate": true}` or `{"annotate": false}`, up to 256 bytes. It uses the
signed writer envelope, idempotency key `device-capabilities`, revision `0`,
and a digest of the entire body. Only a desktop writer carrying `write` may
call it; even a phone with `write` cannot grant capabilities. Scope comes only
from that writer. Phone callers and missing, revoked, inactive, writer or
out-of-scope targets receive the same 404. Invalid signed envelopes receive
401; invalid bodies receive 400. The public shutdown check runs before auth
and returns the neutral 503 with `Retry-After: 300`.

The registry updates the device through the CloudAuth backend's etag
compare-and-set, rechecking its live status and scope on every retry. A
concurrent revocation cannot be overwritten by a stale grant. The read
identity already has the CloudAuth update permission, so this needs no Bicep
change. Deployment and the owner's end-to-end drill are slice S5 of #497.

### Edit queue

The read plane stores phone edits as intents; it never changes the published
snapshot. A phone with the live `annotate` capability submits and checks only
its own edits. The desktop writer pulls the scope queue and acknowledges each
result:

```
POST /api/v1/edits       phone submit
GET  /api/v1/edits       phone status
POST /api/v1/edits/pull  desktop pull
POST /api/v1/edits/ack   desktop acknowledge
```

Submit bodies contain exactly a 32-character lowercase hexadecimal `edit_id`,
an integer `activity_id`, an `rpe` from 1 to 10, and `base_rpe` from 1 to 10
or `null`. The body is limited to 1 KiB. Idempotency is bound to `edit_id`;
the same pending body is safe to retry, a changed body conflicts, and a retry
whose settled status is retained returns that status instead of re-queuing.
Settled statuses are capped at 100, so a high volume of settlements can evict
an older status before its seven-day age limit. A newer edit for the same
activity replaces its pending edit. A queue holds at most 50 pending edits,
and durable daily limits allow 60 submissions per device and 200 per rider
scope.

The desktop pull is oldest first, contains at most 50 edits, and excludes
submitter identity. Ack accepts up to 50 `applied`, `conflict`, or `rejected`
results in an 8 KiB body; unknown ids are ignored. Phone status is bounded to
50 pending and 100 settled entries and reports `pending`, `applied`, `conflict`,
`rejected`, or `expired`. Pending entries expire after 14 days and settled
status is retained for 7 days. Revoked or no-longer-annotating devices are
filtered from pull and their pending edits settle as `rejected`.

## Revoking a lost device

A phone goes missing. The rider does not have to be at the desktop, and they
must not have to wait for a credential to expire — a device credential is
durable by design, which is exactly what makes revoking it the only way to end
its access.

```
GET  /api/v1/devices                          list this rider's devices
POST /api/v1/devices/{credential_id}/revoke   end one device's access
```

Both live on the **read plane**, because both write `CloudAuth` and the read
plane's managed identity is the only one that may. Both are signed with the
writer envelope (`X-Writer-*`, the same `canonical_request` framing, freshness
window and replay guard as every other signed route), and `_writer_auth`
resolves a writer credential *or* a paired device from it. The capability
asserted is `read`, which every writer and every device carries.

**The scope is the caller's, always.** It is `(namespace,
local_user_scope)` taken from the authenticated credential. No request field,
path segment or header names a namespace, a scope, an installation or another
rider, and nothing reads one if it does.

**Who may revoke.** Any credential in the same scope: the desktop writer,
another paired device, or the target device revoking itself. Requiring the
desktop would mean the revocation waits until the rider gets home, with the
lost phone reading their data in the meantime. The cost is that a stolen phone
can revoke its siblings — bounded on purpose, because only *device*
credentials can be revoked here. The desktop's writer credential cannot, so a
stolen device can force a re-pair and nothing more; it can never cut the rider
off from their own sync plane.

**Cross-namespace is 404, never 403.** An id in another rider's namespace, an
id in another local scope, an unknown id, a malformed id, and an id that names
a writer credential, a quota counter or the kill-switch row all return the
identical body, status and headers as every other not-found in this API. A 403
would confirm that a credential exists somewhere the caller cannot see, which
is the whole attack. Revocation is idempotent for the same reason: revoking an
already-revoked device answers exactly as revoking a live one does, so a retry
after a timeout is safe and the status code carries no state either.

**A revoked device fails the way an unknown one does.** `resolve_device`
returns `None` for revoked and unknown alike, so refresh answers the same 404
either way.

**And it fails immediately, not in five minutes.** A reader context is a
bearer token with a 300-second life, so a revocation that only stopped
*refresh* would leave the lost phone reading for up to five minutes — a delay,
not a revocation. Every context minted for a device therefore records the
device that minted it, and `read_context_token` re-resolves that device on
each use: revoked or unknown, the context stops resolving and the read answers
the same 404 as an unknown token. Contexts minted at enrollment record no
device and are unaffected. The cost is one extra table read per read request
on a deployment whose whole monthly bill is a few dollars.

**A quota refusal never blocks a revocation.** The call is metered after the
fact rather than admitted before it, as pairing already is: a rider who has
spent the day's read allowance must still be able to revoke a lost phone. The
budget kill switch does stop it, deliberately — that is a deployment-wide
decision, not a per-rider one.

**The listing carries no key material.** Each entry is `credential_id`,
`label`, `capabilities`, `created_at`, `last_seen_at`, `revoked` and `self`,
built by naming those fields rather than by filtering a stored record, so a
field added to `DeviceCredential` later cannot appear here by default. No
verification key, no subscription key, not even a digest of one, no signature
algorithm, no namespace and no local scope. Revoked devices stay listed and
flagged: "did the revocation stick?" is the question the rider asks next.

`label` is the optional name a device gives itself at pairing (bounded, no
control characters, validated *before* the single-use code is spent).
`last_seen_at` is written on each successful refresh into a row of its own —
never onto the credential record. Rewriting the credential on the refresh path
would race a concurrent revocation and could write the pre-revocation record
back, silently resurrecting the device the rider just revoked.

A device row now carries its own `credential_id` alongside the digest that
addresses it, because a digest cannot be inverted and a rider who cannot see
an id cannot revoke it. The stored id is re-hashed and checked against its own
row key before it is used, so an edited payload describes a row that is
skipped rather than a device that appears in someone else's listing. Devices
paired before this change carry no id in their row and are not listed; they
remain revocable by id.

### Offline end-to-end proof

`tests/test_cloud_api.py` exercises this contract entirely through
`create_cloud_app` and `TestClient`. One fixture creates two installations and
two riders, uploads distinct objects, pairs two read-only devices per rider,
and proves that each reader sees only its own object and scope revision. It
also tries an object-id read, a `since=` replay, a cross-rider revoke, and
rider A's subscription key with rider B's signature.

Header manipulation is proven elsewhere, and deliberately not by the two-rider
fixture. That fixture sends forged namespace, installation, scope and
credential headers, but the reader plane does not read any of those names, so
the assertion would hold with plain valid headers too; it is kept only as a
guard against someone later introducing header-based scope selection. The
headers the reader plane actually reads are covered by
`test_reader_context_requires_the_apim_verified_subject_proof_by_default`,
`test_non_ascii_reader_auth_headers_fail_closed` and
`test_configured_gateway_proof_cannot_be_forged_with_boolean_marker`. Cross-scope object and revoke targets are identical
404s, never 403s; the mixed credential is rejected as an authentication
failure. A correctly signed, well-formed device batch is rejected without
changing the writer's revision.

A second test revokes a device, checks its already-issued context immediately,
then recreates the app over the same durable test backend and checks both that
context and signed refresh again. `tests/vectors/cloud_objects_v1.json` is
loaded by the Python and Swift suites so every published object kind is
decoded from one fixture. These proofs are local and require no deployment,
Azure subscription, credentials, or spend measurement; real cost measurement
is tracked separately in issue #242.

### The expired-row sweep

`CloudAuth` accumulates rows that nothing will ever read again: a reader
context and its index per refresh, a replay claim per signed request, spent
invitations and spent pairing codes. Azure Tables has no TTL, so until now the
table grew without bound — nothing could delete a row, because no managed
identity held a table `entities/delete` action.

`readAuthSweepRole` grants the read identity one, through
`authSweeperRoleDefinition`: a custom role whose only data action is
`entities/delete`, assignable only to the `CloudAuth` table. It is a separate
role rather than a fourth action on `authManagerRoleDefinition` so the grant
that removes rows is legible and assignable on its own. The sync identity is
unchanged and holds read-only on `CloudAuth`.

`ExpiredRecordSweeper` runs the sweep opportunistically, on routes that have
already written: a pass bounded twice over — 200 rows examined per record
kind and at most 200 deleted in total — at most once every 900 seconds per
replica, logged and swallowed on failure, after the request's real work is
durable. Both bounds are latency somebody's refresh is paying for, and both
are set against the write rate they must keep up with: four devices refreshing
every five minutes write roughly 3,500 expiring rows a day, about 36 per
quarter-hour, so a steady-state pass is short and a backlog drains over a few
hours instead of in one long request. A retention rule with no enforcement was
the alternative and was rejected — there is no operator CLI and no cleanup job,
so a documented rule would have bounded nothing.

**It cannot delete the kill switch.** Azure table roles cannot be conditioned
on a row key, so the grant itself reaches every row in `CloudAuth`. Three
things in the application stand between it and the two rows that matter:

- **An allowlist of record kinds.** A row is a candidate only because its kind
  is named in `SWEEPABLE_RECORD_KINDS` (`context`, `context-index`,
  `invitation`, `device-pairing`, `nonce`), never because a scope or expiry
  test happened to match it.
- **A denylist, checked at construction and again on every pass.**
  `NEVER_SWEEP_RECORD_KINDS` names `kill-switch`, `quota-counter`, `writer`,
  `device`, `device-seen` and `health`. Constructing a sweeper over any of
  them raises.
- **Expiry.** Only a row already past its own `expires_at` plus a 300-second
  grace window is removed. The kill-switch and counter rows carry no
  `expires_at` at all, so even inside the allowlist they would never qualify;
  and a row whose payload will not decode is treated as live and left alone.

An absent kill-switch row reads as *enabled*. Deleting one would therefore
re-enable spending on a deployment somebody deliberately killed — no error, no
log, and the next `state()` refresh inside the 30-second TTL reporting a
healthy deployment. `tests/test_cloud_security.py` sets the switch, runs the
sweep and asserts `read_kill_switch(backend)` still reports it disabled.

Deleting an *expired* replay claim cannot re-open a replay: a request carrying
that nonce is outside the 300-second timestamp-freshness window long before
its claim expires at 600 seconds. Deleting an unexpired one could, which is
why expiry is the whole test.

## Deleting a rider's data: the scope wipe

Cloud sync stores heart rate, body weight and ride history. There has to be a
way to take it back out, and that way is deliberately **not** a flag on the
sync client. The sync identity's storage roles carry no delete action at all,
which is what stops a compromised writer destroying data, so deletion is a
separate privileged path run by a different principal.

`wattracker.cloud.wipe.wipe_scope(namespace, local_user_scope,
irreversible=True, store=..., security_backend=...)` is the library entry
point. There is no CLI yet (#169) and no HTTP route yet — the route and the
desktop's "delete everything I have synced" button land after #305 rewrites
the admission path. The function takes an already-verified namespace, exactly
as every other path here does; no caller-supplied namespace or scope ever
reaches it.

### It is irreversible, and that is the choice

`RECOVERY_RETENTION` keeps an ordinary *tombstoned* object recoverable for
seven days — the rider deleted one ride and wants it back. A scope wipe
deliberately does **not** honour that window. Honouring it would mean "delete
everything I have synced" leaves every byte in the store for a week, still
readable with `include_deleted=True` and still restorable by
`recover_deleted`, which is precisely what was asked to be gone. So the wipe
purges outright, and `irreversible=True` is a required keyword argument with
no default: a wipe cannot be performed without typing the word.

One copy outlives the call and it is not the application's. The storage
account sets a 7-day blob soft-delete window (`deleteRetentionPolicy` in
`infra/azure/main.bicep`). Those copies are reachable only by an Azure account
owner through the storage platform — never by this application, any credential
it issues, or any identity it deploys. It is documented rather than switched
off, because it is the deployment's only protection against an accidental
purge.

### What goes, in order

Credentials first, data last. Taking access away before taking the data away
means a sync in flight cannot write a fresh object into a scope that has
already been emptied, and an invitation cannot be redeemed into a credential
for a scope that is about to stop existing. It also decides what a *partial*
wipe looks like: what is left over is data nobody holds a credential for,
never a live credential pointing at data that is half gone.

1. `writer` rows for the scope — the desktop's sync credential.
2. `device` rows, and the `device-seen` row each one owns.
3. `context` rows, and the `context-index` row each one owns.
4. `invitation` and `device-pairing` rows — anything still redeemable into a
   credential for the scope.
5. Then the objects, their blobs, the batch idempotency markers and the
   scope's revision row — and then everything else still sitting under the
   scope's blob prefix, whether a row named it or not.

Step 5 is why a re-sync gets a clean scope rather than a half-restored one. A
scope emptied of objects but left at revision 3 refuses a fresh install's
first batch forever — `StaleRevision`, because 1 ≤ 3 — and a surviving batch
marker replays an old `ApplyResult` describing bytes that no longer exist.

### The wipe is defined by the container, not by the table

The rows are walked first, because a row is the only thing that pairs a blob
with an object id and a byte count. The rows are **not** the definition of
what is there. `_put_object` uploads the blob and *then* upserts the row, so a
crash, a dropped connection or a 500 between those two writes leaves a blob
holding heart rate, watts and body weight with no row naming it. `get` never
returns it, so nobody ever notices it exists. A wipe driven only by the table
never enumerates it either, and it would sit in the container after the rider
asked for deletion — while the receipt reported a clean sweep. That needs no
attacker; it is ordinary failure.

So the purge finishes by listing the `f"{namespace}:{scope}/"` blob prefix and
deleting everything still under it. The prefix is provably this rider's alone:
a local scope cannot contain `/`, so `ns:rider/` is not a prefix of
`ns:rider2/…`. Those blobs are counted separately, in `ScopePurge.orphans` and
`ScopeWipeReport.orphans`, and logged at warning level — the data is gone
either way, but a non-zero count is evidence that an earlier sync was
interrupted mid-object and is worth knowing about. The blob listing is the one
coordinate source here the service controls rather than this code derives, so
a returned name outside the prefix is refused and counted in `skipped`, the
same rule `BlobName` gets.

The scope lease blob (`__lock`) lives under that prefix too. It is excluded
from the prefix pass and deleted immediately afterwards instead — not so that
it survives, it does not, but because the pass runs while the lease on it is
held and deleting a leased blob without its lease id fails the call and then
fails the release. It is written as zero bytes and used only as a lease
target, so it holds nothing of the rider's.

A row that is already gone is not a failure. `delete_entity` returning 404
means the row reached the state the call wanted, so it is swallowed exactly as
a missing blob is; raising instead abandoned the rest of the partition
part-way through, *after* step 1–4 had deleted every credential that could
reach what was left. `_not_found` is strict — a mapped `ResourceNotFoundError`
or a structured 404, nothing else — so a 403, a 401 or a 5xx still propagates
and still stops the purge.

`device-seen` and `context-index` carry no namespace of their own, so neither
can be matched on a scope, and walking those two kinds blind is exactly how a
wipe would reach into another rider's rows. Each is reachable only through the
row that owns it — which means the *derivation* of its key is the only access
control there is, so it cannot be a bare read of a payload field. The read
plane holds `entities/write` on `authTable` and can rewrite any payload, so a
`credential_id` or `context_id` edited to name another rider's row would
otherwise turn one rider's wipe into a deletion of theirs. Each key is proved
against the record claiming it instead:

- a `device` row re-derives `sha256(credential_id)` and requires it to equal
  the row's own key — the same check `_device_id_from_value` already applies
  to the device listing;
- a `context` row cannot do that (its key digests the token, its companion's
  key digests the context id), so the `context-index` row is read back and
  required to name *this* context row in its `token_digest`.

A record that cannot prove a companion has that companion left alone and
counted in `skipped`. The record itself is still deleted: a tampered payload
does not stop it authenticating — `_find_device_locked` and
`read_context_token` resolve from the row's own address and never read the
edited field — so leaving it would leave a live credential behind a wipe.

A blob is likewise deleted by the name `AzureTenantStore` derives from the
partition and object id, never by the `BlobName` the row stores. A row whose
stored name disagrees is counted in `skipped` and the name it points at is
left alone — but the derived name is deleted regardless, because it is
provably inside this partition and the row goes either way. Skipping it
entirely left the rider's own ride data at that name with nothing pointing at
it: unreachable by `get`, by `recover_deleted`, and by any later wipe.

An `object:` row whose key yields no valid object id is the one row a purge
**keeps**. `_row_key` validates on write, so the application cannot produce
one; it takes `entities/write` on `CloudObjects`, the same compromised sync
identity as the tampered `BlobName` above. No blob name can be derived from
such a key, so the row cannot be paired with anything — and deleting it
anyway destroyed the only surviving evidence that an unvalidated key had been
written to the table. The rider's data is not what is kept: the prefix pass
reaches the blob the row key can no longer name, so the data goes and an empty
inconsistent row remains, counted in `skipped` and visible to the next
operator who looks. It is never counted in `objects`, which is a receipt of
rows actually removed.

### What survives a wipe, and why

- **The budget kill switch.** An absent `kill-switch` row reads as *ENABLED*,
  so deleting it would silently re-enable spending and the public API on a
  deployment somebody deliberately killed — no error, no log. A wipe is most
  likely to be run exactly when the switch is most likely to be thrown. Two
  things stop it: the row lives in `CloudControl`, which the operator wipe
  roles are **not** assignable to, so the grant cannot reach it; and
  `WIPE_PROTECTED_RECORD_KINDS` excludes the kind by name anyway, because a
  wipe whose safety is an emergent property of the scope filter is a wipe
  whose safety depends on the thing this change edits.
- **The daily quota counters.** Unlike the switch, `quota-counter` rows *are*
  keyed by `(namespace, scope)`, so a scope filter would find them. They are
  kept because an absent counter reads as *zero*: wiping them would turn
  wipe-then-re-enrol into an unlimited daily budget on a deployment whose only
  cost control is those rows, and the installation-subject counters are shared
  with the other rider, so deleting one would refund a stranger's spending. A
  counter row is a byte count, a request count and a UTC date — no heart rate,
  no weight, no ride — and it is reclaimed in place by the first charge of the
  next day, so keeping it leaks nothing and grows nothing.
- **Replay claims.** A `nonce` row is keyed by an unrecoverable digest, so one
  scope's claims cannot be selected; and deleting an unexpired claim re-opens
  a captured request to replay. They expire within 600 seconds on their own.
- **Every other scope.** Rows are matched on the *payload's* namespace and
  local scope with constant-time whole-field comparisons, never on a prefix or
  a row key. A row whose payload will not decode is left where it is and
  counted in the report's `skipped`: a row nobody can read is a row nobody can
  prove belongs to this rider. `skipped` also covers an unproven companion
  row, an object row whose stored `BlobName` was not followed, an object row
  whose key yields no object id (kept, once its blob is gone), and a blob name
  the listing returned from outside the scope's own prefix. A non-zero count
  means something in the scope disagrees with the thing that addresses it.
- **An empty row with no data behind it**, in the one tampered case just
  described. This is the only rider-addressable residual inside the
  application's own storage, and it holds no ride data — only a row key, a
  revision number and a byte count. Everything a rider synced is gone.

Stated plainly for the rider: **after a wipe, nothing the rider synced remains
in the container or the tables.** The one copy that outlives the call is the
storage account's 7-day blob soft-delete window described above, which no
credential this application issues can read.

### The identity that runs it

`operatorWipeBlobRoleDefinition` and `operatorWipeTableRoleDefinition` are two
custom roles: blob read + delete on `wattracker-objects`, and entity read +
delete assignable only to `CloudObjects` and `CloudAuth`. They are assigned
behind two independent switches, both off in `main.bicepparam`, so the default
deployment defines the capability and gives it to nobody:

- `operatorWipePrincipalId` names an operator principal (#169's CLI);
- `enableAccountWipe` gives them to the **read identity** and, in the same
  deployment, sets `WATTRACKER_CLOUD_ALLOW_ACCOUNT_WIPE=1` on the read app, so
  the rider wipe route and its grant cannot diverge (owner decision,
  2026-09-26). The accepted risk: a compromised read app can delete cloud
  copies, which are replicas of each rider's desktop, and it could already read
  all of them. Setting it back to false removes only the route flag: the
  deployment is incremental, so the read identity's four wipe assignments stay
  until they are deleted by hand (`infra/azure/DEPLOY.md`, "Rollback").

The sync identity is unchanged and still holds no delete anywhere.

Before it deletes anything, the route proves delete permission on the object
blobs, `CloudObjects` and `CloudAuth` by deleting random keys that cannot exist.
"Not found" means allowed. A 403 or any other error means `503 cloud wipe
unavailable` with nothing deleted. This covers the minutes of RBAC propagation
during which a credentials-first wipe would otherwise strand the data.
The purge also holds the scope's blob lease, which needs `blobs/write`. The
same switches assign `wipeLockRoleDefinition` for that. Its only action is
`blobs/write`, and every assignment carries an ABAC path condition confining it
to `<64-hex namespace>:<scope>/__lock`. The read app can delete rider data but
can't overwrite it. `infra/azure/DEPLOY.md` covers turning the wipe on and gives
the exact condition. The condition is unverified live; if it is wrong, the
probe refuses the wipe with 503.

`CloudControl` is absent from both roles on purpose: not being able to delete
the kill switch is better than being trusted not to.

`tests/test_cloud_scope_wipe.py` proves each of these. It sets the kill switch,
runs a full wipe and asserts `read_kill_switch(backend)` still reports the
deployment killed **with its reason intact** — asserted on the read, not on the
table contents, because the whole failure mode is that an absent row reads as
healthy. It also builds two installations that share one `local_user_scope`
name, so only the namespace separates them, and proves a wipe of one leaves
the other's objects, revision, credentials, devices and contexts untouched.

The container-defined wipe has its own four:
`test_azure_purge_removes_a_blob_no_table_row_accounts_for` plants the blob a
crash between `_put_object`'s two writes leaves behind and requires the purge
to find it; `test_azure_purge_finishes_the_partition_when_a_row_is_already_gone`
raises a 404 out of `delete_entity` mid-partition and requires the rest of the
scope to still be emptied, then raises a 403 from the same call and requires
it to propagate; `test_azure_purge_keeps_an_object_row_whose_id_cannot_be_derived`
requires the unparseable row to survive and its blob not to; and
`test_azure_purge_will_not_delete_a_listed_name_outside_the_partition` has the
listing return another rider's blob name and requires it to be refused.

There is no two-installation fixture in this repository to reuse — #167's does
not exist, and `tests/test_cloud_device_revocation.py` already says so in its
own docstring — so `tests/test_cloud_scope_wipe.py::riders` builds one.

**A wipe is not a device revocation.** #160's "remove this device" ends one
device's access and leaves every byte of the rider's data in place. A wipe
destroys the data and every credential that could reach it. The two must stay
distinct in any UI that offers both.

## Local offline contract

The desktop app remains the source of truth while offline. The opt-in client
builds bounded, idempotent batches from a separate read-only SQLite connection;
an enclosing worker may queue those batches and retry with bounded exponential
backoff. A failed sync returns `Cloud sync offline — local data and features
are unaffected.` and never blocks local rides, planning, import, or export.
Pairing is explicit and revocable; local data is not deleted because cloud sync
is unavailable.

Publisher audit: activity summary fields (`start_time`, duration, distance,
power/heart-rate summaries, NP, IF, TSS, and activity RPE) match the local
activity read summary; hidden duplicate rides are excluded; stream power uses
the active correction ranges used by local activity reads; and no weight is
published (weight is resolved at read time for display/scaling only). Filename,
local IDs, and other local-only fields are intentionally excluded from the
cloud payload. Enabled desktop sync publishes a bounded `stream-<id>` object
for every published ride with at least one plottable power, heart-rate,
cadence, or altitude channel, not only for recently opened rides. Oversized
decoded source streams keep the 512 KiB guard for activity-detail and other
derived calculations; stream publication has a separate 4 MiB bound, then
immediately downsamples eligible streams to bounded objects rather than
exposing the source arrays. Sources beyond that stream-only bound are omitted.
The stream object is fetched only after a mobile rider opens the ride; a ride
with only a `time` channel (or no finite plottable samples) has no stream
object, so the clients' existing 404 / “No recorded streams” handling remains
correct.
History cutoffs and dirty/republish tracking remain out of scope for #173
(#172 and #157).
Legacy read-only snapshots without `duplicate_of` retain all activities, and
snapshots without a complete correction table publish streams without masking.
Publisher streams are downsampled to at most 1,500 points per channel. The
payload validator permits up to 16,384 array items for realistic long streams;
the 512 KiB object limit still applies to published objects, while the normal
512 KiB decoded-input guard and separate 4 MiB stream-publication bound keep
decompression bounded.

The deployed container entrypoint is `python -m wattracker.cloud.runtime`. It
constructs `AzureTenantStore` with managed identity and Storage service
endpoints; shared credential/context state is persisted in the separate
`CloudAuth` table, and replay claims plus daily quota counters in `CloudReplay`
on the sync plane and in `CloudAuth` on the read plane. The `CloudControl` table
holds the kill switch and is read by both planes. The in-memory stores are
test-only. Images, server secret,
operator token, storage account, and exact origin are deployment inputs. The
production runtime disables gateway proof and verified-subject compatibility
gates; containers reject requests that merely forge a boolean marker or
certificate header.

### Reproducible cloud-image verification

Run these commands from the repository root on a Docker host with Buildx. They
build the same `linux/amd64` target used for deployment and deliberately name
the local candidate so all subsequent commands inspect the image that was
built. Docker and Azure tooling are not prerequisites for editing this document;
when either is unavailable, record the command below as **unverified** rather
than inferring its result.

```sh
WATTRACKER_CLOUD_IMAGE=wattracker-cloud-verify:local
docker buildx build --platform linux/amd64 --load \
  --build-arg WATTRACKER_CLOUD_COMMIT="$(git rev-parse HEAD)" \
  --tag "$WATTRACKER_CLOUD_IMAGE" -f Dockerfile.cloud .
docker run --rm --platform linux/amd64 --entrypoint python "$WATTRACKER_CLOUD_IMAGE" -c \
  'import cryptography, azure.identity, azure.storage.blob, azure.data.tables; import wattracker.cloud.api, wattracker.cloud.runtime'
docker image inspect "$WATTRACKER_CLOUD_IMAGE" --format 'image={{.Id}} size_bytes={{.Size}}'
docker buildx imagetools inspect python:3.12-slim
```

The import command verifies the Azure Identity, Blob Storage, and Tables
dependencies, plus both cloud application modules. `docker image inspect`
prints the actual local image size in bytes. `imagetools inspect` resolves the
base-image manifest and its `linux/amd64` digest; retain that output as the
base-image provenance. The final PR must report the actual image size and
base-image provenance from these command outputs, not estimates or tag names
alone.

The Dockerfile `HEALTHCHECK` is deliberately only an import check for
`wattracker.cloud.runtime`; it does not start the web app, authenticate to
Azure, or prove HTTP readiness. The production entrypoint requires real,
managed deployment configuration: a base64 server secret of at least 32 bytes,
an operator token of at least 32 characters, storage-account name, Azure client
ID, and a usable managed identity with the required storage/table access. Do
not put those values in a command, shell history, CI log, or committed env file.

Only when a real deployment environment makes those values and managed identity
available, start the candidate with a non-committed, permission-restricted env
file and then check the unauthenticated root refusal:

```sh
WATTRACKER_CLOUD_IMAGE=wattracker-cloud-verify:local
set -e
cleanup() {
  docker rm --force wattracker-cloud-verify >/dev/null 2>&1 || true
  rm -f /tmp/wattracker-cloud-root.txt
}
trap cleanup EXIT
docker run --detach --name wattracker-cloud-verify --platform linux/amd64 \
  --env-file .cloud-runtime.env --publish 127.0.0.1:8000:8000 "$WATTRACKER_CLOUD_IMAGE"
WATTRACKER_HTTP_STATUS=$(curl --retry 20 --retry-connrefused --retry-delay 1 --silent --show-error \
  --output /tmp/wattracker-cloud-root.txt \
  --write-out '%{http_code}' http://127.0.0.1:8000/ || true)
docker logs wattracker-cloud-verify
test "$WATTRACKER_HTTP_STATUS" = 404
test -f /tmp/wattracker-cloud-root.txt
! rg --fixed-strings 'Traceback' /tmp/wattracker-cloud-root.txt
```

`GET /` is intentionally not a health endpoint or API route: an unauthenticated
request to it returns `404`. The check above verifies that refusal has no
traceback; it must not be substituted with an invented root or health route.
If the runtime cannot be started against real Azure configuration, the run and
HTTP checks are unverified locally. The `EXIT` trap cleans up the temporary
container and response file after either a successful or failed attempt; if
startup fails, use `docker logs wattracker-cloud-verify` before exit.

The enabled `containerized` PR job runs this build explicitly for
`linux/amd64`, verifies the in-image cloud imports, and prints the built image's
ID and size plus the `python:3.12-slim` base-image manifest/provenance. It does
not have Azure credentials or managed identity, so it cannot prove
Azure-backed startup or the unauthenticated `GET /` refusal. Those checks
remain unverified locally unless run in a real deployment environment.

CI enforcement options: the PR job provides hosted, credential-free coverage
for Dockerfile, dependency, image-size, and base-provenance regressions. A
separate manual or protected-environment deployment smoke test can run the
startup and `GET /` refusal check with managed identity, but it adds cloud cost,
credential scope, and environment coordination. Keep that runtime smoke test
separate from the PR job unless one of those tradeoffs is explicitly accepted.

## Operations and cost

The Bicep monthly budget is `$10`, with percentage alerts at 50%, 80%, and
100% of that amount. The 80% and 100% notifications invoke authenticated
Azure Function routes outside Container Apps: `disable-writes` persists the
80% state with reason `budget 80%`, and `disable-public-api` persists the 100%
state with reason `budget 100%`. The Function is a separately deployed Flex
Consumption app with VNet integration on the dedicated budget-hook subnet;
there is no outbound IP list to synchronize. See
[`docs/azure-gateway-decision.md`](azure-gateway-decision.md) for the deployment
contract and drill. Supply `budgetStartDate` and `budgetEndDate` explicitly so
the budget period is current and is not inherited from a stale template date.

**The app-side daily quota counters are durable.** Uploaded bytes, stored
objects, read bytes, and read requests are each counted per rider scope *and*
per installation in a shared table row, charged with the same etag-guarded
compare-and-swap that `claim_replay` uses for nonce claims. A counter therefore
survives a process restart and is shared by every replica charging it, which is
what makes it a real limit here: the container apps run at `minReplicas: 0` and
cycle constantly, so a process-local counter is reset by the platform several
times a day and enforces nothing. `CloudState.create(...,
require_persistent_security=True)` refuses a non-durable quota manager at boot,
the same way it refuses an in-memory auth backend. The process-local manager
remains for tests and local development.

The admission guard runs only after a request has authenticated, so it does
not limit anonymous traffic. It is a process-local load shaper for each
replica; it is not a durable gateway rate policy. Durable daily counters apply
after the request has passed the relevant authentication boundary, and
exact-origin CORS constrains browsers but does not constrain non-browser
callers. These controls must not be described as equivalent to the gateway
rate policy that was removed.

Counters are addressed by `(namespace, scope-or-installation, metric)` and
carry their UTC day inside the row; the first charge of a new day reclaims that
row in place and discards yesterday's total. A counter row is never deleted —
`quota-counter` is one of the record kinds the expired-row sweep is forbidden
to touch, and it carries no expiry to qualify on — and nothing accumulates: the
row count is bounded by the number of (subject, metric) pairs, not by elapsed
days. Counter rows live in the same table each plane already
writes for replay claims — `CloudAuth` for the read plane, `CloudReplay` for
the sync plane — so no new table and no new role is required. The two planes
therefore count into separate tables, which bounds a rider's worst case at one
daily allowance per plane rather than one per replica or per restart.

`max_stored_bytes_per_scope` is a level rather than a daily counter: it is
asserted against the object store's own usage, which is already durable, and it
is checked before anything is charged so a scope over its storage cap does not
also burn its daily upload allowance.

Two app-side limits stay deliberately process-local, because they shape one
replica's instantaneous load rather than a day's spend: the
100-request-per-second global window and the backend concurrency limits. The
latter is two limits: each namespace may hold `max_backend_concurrency` (2)
in-flight backend calls and the process as a whole
`max_total_backend_concurrency` (16), so one installation's slow calls cannot
refuse another's. They are load shapers, not global security or billing quotas; the
durable application counters are the authoritative daily limits.

**The budget kill switch is durable.** It is the last line of cost protection,
so it is not a boolean in a replica that scales to zero — it is one row in the
dedicated shared `CloudControl` table, read on the admission path of every
request.

*Two levels, matching the two budget thresholds.* `public_enabled` is the wider
one: every route, read or write, checks it, so clearing it stops the
deployment. `writes_enabled` stops only the sync plane's admissions. They are
stored independently, because the 80% and 100% actions fire independently and
may arrive in either order.

*It lives in `CloudControl`, not in the plane's own quota table.* The counters
split by plane because each identity may write only its own table; a kill
switch that split the same way would be two switches, and throwing one would
leave the other plane serving. Every plane can *read* `CloudControl`, so every
plane obeys the switch; only the external budget Function can write it, so the
Container App identities cannot mutate the switch they obey.

*Staleness window: 30 seconds.* A replica caches what it read for 30 seconds
and no longer — `KILL_SWITCH_TTL_SECONDS`, capped at 60 by
`KILL_SWITCH_MAX_TTL_SECONDS`, which is refused at construction rather than
left to review. The window is a ceiling, not a hint: the cache is replaced,
never extended, so a cached "enabled" cannot outlive it, and a refresh that
fails drops the cache instead of falling back to it. The bound is chosen
between two costs. A switch that takes an hour to bite is a log entry, not a
kill switch; a read per request puts a table transaction in front of every
admission on a deployment whose whole bill is a few dollars a month. At 30
seconds a replica reads at most twice a minute regardless of traffic, and the
worst case after the switch is thrown is 30 seconds of continued service on
replicas that were already warm. A replica that starts *after* the switch was
thrown has no cache at all and reads the row on its first request, which is the
property the process-local flag never had.

*It fails closed.* An unreadable or unintelligible kill state refuses the
request — 503 with `Retry-After: 300` — on every route that admits traffic. This
is deliberately the opposite of what the quota paths do with a damaged row:
there, an unparseable counter is reset and healed, because refusing forever
would strand a rider and the ceiling immediately re-applies. The kill switch
has no such bound. It is thrown precisely when spending has already gone wrong,
so reading "carry on" out of an error is the exact failure it exists to
prevent. An absent row is the one reading of "enabled" that is not a guess: a
row is created the first time the switch is set and is never removed.

*Clearing it is an update, never a delete.* Clearing writes both levels
enabled back into the same row — the same shape that makes the quota counters
reclaim their row in place. Since #153 the read identity does hold a table
`entities/delete` action on `CloudAuth`, for the expired-row sweep, so this is
no longer guaranteed by RBAC alone: `kill-switch` is named in
`NEVER_SWEEP_RECORD_KINDS`, it carries no `expires_at` to qualify on, and
`tests/test_cloud_kill_switch.py` fails the build if any kill-switch path
reaches for a delete. See "The expired-row sweep" above.

*Operator path.* `wattracker.cloud` exports `read_kill_switch`,
`set_kill_switch`, `disable_writes` (the 80% action), `disable_public_api` (the
100% action), and `clear_kill_switch`. They take a state backend rather than a
running app, so the switch can be thrown and cleared while every replica is
scaled to zero. `set_kill_switch` requires both levels: a partial update would
have to read the level it is not changing, and a read that fails during an
incident is exactly when the write most needs to land. `disable_writes` uses an
etag-guarded partial update, preserving a concurrent 100% shutdown rather than
allowing a delayed 80% notification to re-enable the public API. It still
checks availability first and raises rather than guessing when that read
fails. `disable_public_api` uses a monotonic full declaration that only ever
removes capability and therefore needs no readable prior state. The operator
CLI in #169 is the intended caller of all five.

`CloudState.create(..., require_persistent_security=True)` refuses a
process-local kill switch at boot, for the same reason it refuses non-durable
quota counters: in a scale-to-zero deployment a process-local switch does not
merely forget, it re-enables.

Operators must also alert on auth failures, sync conflicts, queue age, storage
availability, Function failures, and Container App restarts. Budgets and
quotas reduce surprise but do not guarantee a zero bill: Azure may charge for
provisioned services, egress, monitoring, Functions, and usage before an alert
fires. The 80% action disables new writes; the 100% action disables public APIs.
The external Function is a deployment-supplied authenticated automation hook
and must be exercised before production. A budget notification alone is not a
hard billing ceiling.

## Acceptance checklist

- [ ] `az deployment group validate` and Bicep build pass with tenant values.
- [ ] Confirm both Container Apps expose HTTPS ingress with `allowInsecure:
      false`, and all route credentials/signature checks work without gateway
      headers.
- [ ] Confirm storage public network access is enabled only for service-endpoint
      routing; anonymous blobs, Shared Key, and HTTP are disabled; TLS 1.2 is
      enforced; the firewall is deny-by-default.
- [ ] Resolve Blob/Table names from the ACA service-endpoint subnet and the
      dedicated Flex budget-hook subnet; verify the firewall admits only those
      virtual-network sources.
- [ ] Verify each managed identity has only its documented data-plane role —
      in particular, `entities/delete` on `CloudAuth` is held by the read
      identity alone through `authSweeperRoleDefinition`, the sync identity
      holds neither `operatorWipeBlobRoleDefinition` nor
      `operatorWipeTableRoleDefinition`, and the read identity holds them only
      when `enableAccountWipe` is true.
- [ ] With `enableAccountWipe` true, confirm the read identity's
      `wipeLockRoleDefinition` assignment shows the lock-path ABAC condition,
      and that a `blobs/write` by that identity to an `object:*.json` blob is
      refused with 403 while a wipe of a test scope succeeds.
- [ ] Confirm `operatorWipePrincipalId` is empty unless a named operator
      principal is meant to hold the wipe roles, and that neither wipe role is
      assignable to `CloudControl`.
- [ ] Throw the kill switch, let the read plane sweep, and confirm the switch
      still reads disabled. An absent row is enabled; a missing table refuses
      startup.
- [ ] Revoke a device and confirm its refresh and its reads both fail exactly
      as an unknown device's do, across a replica restart.
- [ ] Verify enrollment rejects an unapproved operator/device and pairing tokens
      are one-time, expiring, revocable, and absent from logs.
- [ ] Exercise read, push, status, exact-origin CORS, durable application
      quotas, and the 503 kill switch.
- [ ] Drill the kill switch against a *cold* deployment: throw it, scale every
      replica to zero, and confirm the next request is still refused. A drill
      against a warm replica proves only that the cache was invalidated.
- [ ] Test offline queueing, restart/retry, idempotent replay, and conflict
      reporting without blocking local use.
- [ ] Trigger the 50%, 80%, and 100% budget thresholds in a non-production
      subscription; confirm the Function hook persists both kill-switch levels,
      survives app restart, and can be cleared explicitly.
