# Durable OAuth client storage

The Container App keeps Entra sign-in state in FastMCP's OAuth proxy store:
upstream tokens, refresh tokens, JTI mappings, refresh metadata, and dynamically
registered MCP clients. FastMCP 3.4.7 defaults that store to an encrypted
directory on the container filesystem. Container Apps does not persist that
disk across restart, redeploy, or replica replacement, so every user had to
sign in again.

This server now passes `AzureProvider` an encrypted Azure **Blob** Storage
store when `OAUTH_STORAGE_ACCOUNT` and `OAUTH_STORAGE_ENCRYPTION_KEY` are set.

## Why Blob Storage

`fastmcp==3.4.7` depends on `py-key-value-aio==0.4.6`. That release has no
Azure Blob store, so this repo includes a small Blob-backed key-value store
(`friend_mcp.oauth_storage.AzureBlobStore`) authenticated with the Container
App managed identity (`DefaultAzureCredential`).

Azure Files is not used. SMB locking is a poor fit for this OAuth state, and
SQLite must never be placed on a Files share. Blob needs no volume mount.

JWT signing still derives from `AUTH_CLIENT_SECRET`. Leave that secret
unchanged. Durable storage uses a separate Fernet key. Rotate that key by
setting `ROTATE_OAUTH_KEY=1` and following the re-encrypt steps below.

The helper lives in `friend_mcp/oauth_storage.py` so vault-mcp can reuse it.

## Runtime behaviour

| Environment | Storage env | Result |
| --- | --- | --- |
| Local (`OAUTH_REQUIRE_DURABLE_STORAGE` unset, no `CONTAINER_APP_NAME`) | unset | FastMCP local encrypted disk store, plus a startup warning |
| Any | account + Fernet key set | Encrypted Azure Blob store via managed identity |
| Any | only some storage vars set | Process refuses to start |
| Production (`OAUTH_REQUIRE_DURABLE_STORAGE=1` or `CONTAINER_APP_NAME` set) | unset | Process refuses to start |
| Production | set, but probe fails | Process refuses to start; no fallback to local disk or memory |

`OAUTH_STORAGE_CONTAINER` defaults to `oauth-state`. The container must already
exist; the server does not create it.

Startup, when durable storage is required, uses the sync Blob SDK so the async
client is created later on the server event loop:

1. Confirm the container exists.
2. Write, read back, and delete a probe blob (fails a read-only role).
3. Decrypt a persistent canary blob, creating it if absent (fails a wrong key).
   The probe verifies the canary and does not rewrite it.
4. Delete expired blobs in every collection except client registrations.
   A blob deleted by the serving revision, or one corrupt blob, is skipped.
5. If `OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS` is set, re-encrypt every
   readable entry under the current key with a conditional ETag upload,
   making up to 3 attempts on a 412, then rewrite the canary last. Undecryptable
   blobs are skipped and counted. If a blob still conflicts after those
   attempts, the canary stays under the previous key.

Do not put a lifecycle rule on the whole container. That would delete live
client registrations. Expiry is stored on each blob and enforced on read and
at startup.

After the first deploy of this change, **existing users must sign in once
more**. Their current tokens live on the old container disk, which this store
does not read.

Refresh-token exchange is serialized per refresh token inside one process.
`deploy.sh` keeps `--max-replicas 1`. A rolling deploy that briefly runs two
revisions can still overlap across processes; keep that window short.

## `deploy.sh` env updates

The registry name is stable (`acrjarvismcp` unless `ACR_NAME` is set). Each
build tags the image with the git SHA, so a rerun rolls out a new image
string. `deploy.sh` also sets registry credentials and a unique
`--revision-suffix`, so a secret-only change still creates a revision.

`az containerapp update` does not take `--secrets`. The script writes secrets
with `az containerapp secret set`, then one update sets image, env, and the
revision suffix. An existing app that is about to receive auth is not given
an earlier image-only revision.

`--set-env-vars` merges. `--replace-env-vars` would drop `KEY_VAULT_URL`,
`JARVIS_*`, and the durable OAuth storage settings.

When `ROTATE_OAUTH_KEY` is unset, `deploy.sh` removes
`OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS`. It refuses a changed Fernet key
unless `ROTATE_OAUTH_KEY=1`, and it refuses that finish step while another
active revision still references a different key secret. It does not remove
old key secrets. Do not pass `OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS` to
`deploy.sh`.

Each deploy names the Fernet key secret
`oauth-<first 12 hex of sha256(stripped padded key)>`. The key is
stripped of ASCII whitespace, and an unpadded 43-character key has `=`
appended before hashing, so the padded and unpadded forms share one name.
The client secret is named
`auth-<first 12 hex of sha256(stripped secret)>`, after the same ASCII
whitespace strip. If that name already exists,
`deploy.sh` reuses it and does not overwrite it. A changed client secret
gets a new name. The new revision points at those fingerprint names.

Azure CLI documents that a Container Apps secret key cannot be longer than
20 characters:
https://learn.microsoft.com/en-us/cli/azure/containerapp/secret
Microsoft also documents that Container Apps secret names use lowercase
letters, numbers, and hyphens only:
https://learn.microsoft.com/en-us/azure/container-apps/functions-secrets-app-level
`oauth-<12 hex>` is 18 characters and `auth-<12 hex>` is 17.

Remove an unused fingerprint secret only with:

```bash
scripts/cleanup-oauth-key-secret.sh oauth-<12 hex>
scripts/cleanup-oauth-key-secret.sh auth-<12 hex>
```

That script accepts only those name patterns and refuses to remove a secret
while any revision, active or inactive, still references it. A failed
revision read stops with a one-line error and does not remove the secret.

Azure Container Apps keeps inactive revisions, 100 by default:
https://learn.microsoft.com/en-us/azure/container-apps/revisions
Cleanup checks every retained revision, so it can refuse for many deploys
after a rotation while an inactive revision still references the old
secret. When rotating after a leak, deactivate any remaining revision that
still references the leaked key, then wait until Azure purges that inactive
revision or lower `--max-inactive-revisions` so older revisions are purged
sooner. Rerun cleanup only after no retained revision references the secret.

## One-time Azure setup

Do these steps once, before the deploy that turns durable storage on. Replace
the placeholders. Do not put the Fernet key in git.

```bash
SUBSCRIPTION="Azure subscription 1 - gmail"
RG="rg-jarvis-mcp"
LOCATION="southcentralus"
APP="jarvis-trading-mcp"
STORAGE_ACCOUNT="stjarvismcpoauth"   # must be globally unique
CONTAINER_NAME="oauth-state"

az account set --subscription "$SUBSCRIPTION"

az storage account create \
  --name "$STORAGE_ACCOUNT" \
  --resource-group "$RG" \
  --location "$LOCATION" \
  --sku Standard_LRS \
  --kind StorageV2 \
  --min-tls-version TLS1_2 \
  --allow-blob-public-access false \
  --allow-shared-key-access false

az storage container create \
  --name "$CONTAINER_NAME" \
  --account-name "$STORAGE_ACCOUNT" \
  --auth-mode login \
  --public-access off

PID=$(az containerapp show -n "$APP" -g "$RG" --query identity.principalId -o tsv)
STORAGE_ID=$(az storage account show -n "$STORAGE_ACCOUNT" -g "$RG" --query id -o tsv)

az role assignment create \
  --assignee-object-id "$PID" \
  --assignee-principal-type ServicePrincipal \
  --role "Storage Blob Data Contributor" \
  --scope "${STORAGE_ID}/blobServices/default/containers/${CONTAINER_NAME}"
```

RBAC assignments can take several minutes to apply.

## Key rotation

1. Generate a new Fernet key.
2. Set `OAUTH_STORAGE_ENCRYPTION_KEY` to the new key and `ROTATE_OAUTH_KEY=1`.
   Do not pass `OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS`. Deploy reads the
   previous key from the secret used by the revision serving traffic.
3. Redeploy. The same image tag is fine. Deploy refuses this step if active
   revisions already reference more than one key secret; finish or roll back
   the earlier rotation first. Startup verifies the canary, re-encrypts every
   readable blob under the new key, then rewrites the canary last.
   Undecryptable blobs are skipped and counted in the log. Reads still
   succeed with either key until that pass finishes.
4. While the old revision is still serving, it has only the old key.
   Entries already rewritten under the new key look missing to that
   revision, so some requests can fail during the overlap. Keeping the old
   fingerprint secret is necessary, but it is not enough: once the canary
   is rewritten under the new key, the old revision cannot restart, because
   `probe()` must decrypt the canary. Confirm the old revision is inactive,
   then restart the new revision so a final re-encrypt pass catches writes
   the old revision made under the old key:

```bash
az containerapp revision list -n jarvis-trading-mcp -g rg-jarvis-mcp --all \
  --query "[].{name:name, active:properties.active, traffic:properties.trafficWeight}" -o table
az containerapp revision list -n jarvis-trading-mcp -g rg-jarvis-mcp \
  --query "[?properties.active].name" -o tsv
NEW_REVISION=$(az containerapp show -n jarvis-trading-mcp -g rg-jarvis-mcp \
  --query properties.latestRevisionName -o tsv)
az containerapp revision restart -n jarvis-trading-mcp -g rg-jarvis-mcp \
  --revision "$NEW_REVISION"
az containerapp logs show -n jarvis-trading-mcp -g rg-jarvis-mcp \
  --revision "$NEW_REVISION" --type console --tail 300 --format text
```

   The active list should contain only the new revision before that restart.
   After the restart, check those logs for
   `left N blobs unchanged after concurrent updates; canary stays on the previous key`.
   If that warning is present, restart the new revision again and recheck.
   Do not continue to step 5 while the warning is still in the logs.
5. Rerun `deploy.sh` without `ROTATE_OAUTH_KEY`. The same image tag is fine.
   Deploy refuses this step while another active revision still references a
   different key secret. The script removes the previous env var and leaves
   old fingerprint secrets in place. After no revision, active or inactive,
   references an old secret, remove it with
   `scripts/cleanup-oauth-key-secret.sh oauth-<old fingerprint>`.

Removing `_PREVIOUS` before that restart and re-encrypt pass finishes makes
unread registrations and idle tokens undecryptable. Those clients must sign
in again.

To roll back to an image that is already in the registry, set `IMAGE_TAG` to
that tag. `deploy.sh` checks that the tag exists, then skips the build. A
normal build refuses a dirty working tree.

## Canary recovery and rollback

The canary is `_meta/encryption-canary.json`. Production refuses to start if
it cannot be decrypted with the configured keys.

**Lost current key, old key still known.** Deploy with the recovered old key
as `OAUTH_STORAGE_ENCRYPTION_KEY` and `ROTATE_OAUTH_KEY=1`. Do not invent a
new key. Deploying the recovered key without `ROTATE_OAUTH_KEY=1` is refused,
because the serving revision still references the lost key's fingerprint
secret. Deploy reads that live secret as `_PREVIOUS`. If the canary was
already rewritten under the lost key, `_PREVIOUS` still decrypts it while
that secret remains. Delete `_meta/encryption-canary.json` only after
restoring a key that can decrypt the data blobs, or accept that users must
sign in again. Then follow rotation steps 4 and 5.

**New key deployed without rotation.** `deploy.sh` now refuses a changed key
without `ROTATE_OAUTH_KEY=1`, so this state comes from a manual or legacy
deploy. Startup fails on the canary. If more than one active revision still
references a different key secret, deactivate the failed new-key revision
first; `ROTATE_OAUTH_KEY=1` is refused while two key secrets are active:

```bash
az containerapp revision list -n jarvis-trading-mcp -g rg-jarvis-mcp \
  --query "[?properties.active].name" -o tsv
az containerapp revision deactivate -n jarvis-trading-mcp -g rg-jarvis-mcp \
  --revision "<failed-new-key-revision>"
```

Then redeploy with the new key and `ROTATE_OAUTH_KEY=1`, so the revision can
still read blobs written under the old key. Then follow rotation steps 4 and
5. Or delete the canary and accept a forced sign-in. Deleting the canary
does not re-encrypt old blobs.

**Failed rotation revision.** A rotation revision that never becomes ready
stays active and blocks every later deploy, because active revisions then
reference more than one key secret. Deactivate that revision:

```bash
az containerapp revision list -n jarvis-trading-mcp -g rg-jarvis-mcp \
  --query "[?properties.active].name" -o tsv
az containerapp revision deactivate -n jarvis-trading-mcp -g rg-jarvis-mcp \
  --revision "<failed-rotation-revision>"
```

Before any rollback, roll the new key (B) forward with `ROTATE_OAUTH_KEY=1`
until B is serving. If the image was the failure, set `IMAGE_TAG` to a
known-good tag for that roll-forward. A rollback while the old key (A) is
still serving sets `_PREVIOUS` from A's key, so the rollback revision
cannot read blobs that B already wrote under key B.

**Rollback after rotation.** Roll back only after the newer key's revision
is serving. If more than one active revision still references a different
key secret, deactivate the extra revision first; `ROTATE_OAUTH_KEY=1` is
refused while two key secrets are active:

```bash
az containerapp revision list -n jarvis-trading-mcp -g rg-jarvis-mcp \
  --query "[?properties.active].name" -o tsv
az containerapp revision deactivate -n jarvis-trading-mcp -g rg-jarvis-mcp \
  --revision "<extra-revision>"
```

Set `IMAGE_TAG` to the previous image tag so `deploy.sh` redeploys that image
without rebuilding. Set `OAUTH_STORAGE_ENCRYPTION_KEY` to the old key and
`ROTATE_OAUTH_KEY=1`. After the newer revision is serving, deploy reads that
revision's key as `_PREVIOUS`, so the rollback revision can still read blobs
written under the newer key. Restart after the newer revision is gone, then
rerun without `ROTATE_OAUTH_KEY`. Rolling back to the old key without
`ROTATE_OAUTH_KEY=1` is refused, and that revision would fail the canary
check.

## Local development

Leave `OAUTH_STORAGE_*` unset. Sign-in state stays in FastMCP's local
encrypted disk store. The process logs a warning that those sign-ins will
not survive a container restart.
