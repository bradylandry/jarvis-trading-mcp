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
unchanged. Durable storage uses a separate Fernet key. Rotate that key with
`OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS` (see below). A decrypt miss is treated
as a missing entry, so the client re-registers and the user signs in again
instead of the process crashing.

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

Startup probe, when durable storage is required:

1. Confirm the container exists.
2. Write, read back, and delete a probe blob (fails a read-only role).
3. Decrypt a persistent canary blob, creating it if absent (fails a wrong key).

After the first deploy of this change, **existing users must sign in once
more**. Their current tokens live on the old container disk, which this store
does not read.

Refresh-token exchange is serialized per refresh token inside one process.
`deploy.sh` keeps `--max-replicas 1`. A rolling deploy that briefly runs two
revisions can still overlap across processes; keep that window short.

Expired OAuth transactions and authorization codes are deleted on startup.
Client registrations are left in place.

## `deploy.sh` env updates

`az containerapp update` does not take `--secrets`. The script writes secrets
with `az containerapp secret set`, then updates with `--set-env-vars` and
`--image`. `--set-env-vars` merges into the existing environment.
`--replace-env-vars` would drop `KEY_VAULT_URL`, `JARVIS_*`, and the durable
OAuth storage settings. An existing app is updated with `--image` so a rerun
rolls out the new build without wiping env vars.

## One-time Azure setup

Do these steps once, before the deploy that turns durable storage on. Replace
the placeholders. Do not put the Fernet key in git.

The commands below match the names already used in `deploy.sh`
(`rg-jarvis-mcp`, `southcentralus`, `jarvis-trading-mcp`). Pick a globally
unique storage account name (3-24 lowercase letters or digits).

```bash
SUBSCRIPTION="Azure subscription 1 - gmail"
RG="rg-jarvis-mcp"
LOCATION="southcentralus"
APP="jarvis-trading-mcp"
STORAGE_ACCOUNT="stjarvismcpoauth"   # must be globally unique
CONTAINER_NAME="oauth-state"

az account set --subscription "$SUBSCRIPTION"

# Storage account with Blob service. Disable shared-key access; the app
# authenticates with managed identity.
az storage account create \
  --name "$STORAGE_ACCOUNT" \
  --resource-group "$RG" \
  --location "$LOCATION" \
  --sku Standard_LRS \
  --kind StorageV2 \
  --min-tls-version TLS1_2 \
  --allow-blob-public-access false \
  --allow-shared-key-access false

# Private container for OAuth proxy state. The server does not create it.
az storage container create \
  --name "$CONTAINER_NAME" \
  --account-name "$STORAGE_ACCOUNT" \
  --auth-mode login \
  --public-access off

# Container App system-assigned identity
PID=$(az containerapp show -n "$APP" -g "$RG" --query identity.principalId -o tsv)
STORAGE_ID=$(az storage account show -n "$STORAGE_ACCOUNT" -g "$RG" --query id -o tsv)

# Data-plane role, scoped to the container by default.
az role assignment create \
  --assignee-object-id "$PID" \
  --assignee-principal-type ServicePrincipal \
  --role "Storage Blob Data Contributor" \
  --scope "${STORAGE_ID}/blobServices/default/containers/${CONTAINER_NAME}"

# Fernet key for encryption at rest. Store it as a Container App secret.
# Generate with:
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# Then:
#   az containerapp secret set -n "$APP" -g "$RG" \
#     --secrets oauth-storage-encryption-key="<fernet-key>"
```

RBAC assignments can take several minutes to apply.

Then set the Container App env (or re-run `deploy.sh` with the vars below):

- `OAUTH_STORAGE_ACCOUNT` = the storage account name
- `OAUTH_STORAGE_CONTAINER` = `oauth-state` (or the container you created)
- `OAUTH_STORAGE_ENCRYPTION_KEY` = secretref `oauth-storage-encryption-key`
- `OAUTH_REQUIRE_DURABLE_STORAGE` = `1`

`deploy.sh` does **not** create the storage account, container, or role
assignment.

## Key rotation

1. Generate a new Fernet key.
2. Set `OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS` to the current key and
   `OAUTH_STORAGE_ENCRYPTION_KEY` to the new key (both as Container App secrets).
3. Redeploy. New writes use the new key; reads succeed with either key.
4. After every replica is on the new key, remove
   `OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS`.

If a blob cannot be decrypted with the configured keys, that entry is treated
as missing. The MCP client re-registers and the user signs in again.

## Local development

Leave `OAUTH_STORAGE_*` unset. Sign-in state stays in FastMCP's local
encrypted disk store. The process logs a warning that those sign-ins will
not survive a container restart.
