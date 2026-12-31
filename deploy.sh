#!/usr/bin/env bash
# Deploy the Jarvis Trading MCP to Azure Container Apps in the gmail subscription
# (uses the credits), with OAuth on the landrycmd tenant and the backend token pulled
# from Key Vault via the app's Managed Identity. Review + fill the vars, then run.
#
# Prereqs (one-time):
#   - Backend X-API-Token stored as a Key Vault secret (see KV_SECRET below).
#   - App registration created in the LANDRYCMD tenant AFTER the first deploy gives you
#     the URL: redirect URI = https://<fqdn>/auth/callback. Then re-run with AUTH_* set.
#   - Durable OAuth Blob storage (docs/oauth-durable-storage.md). This script does not
#     create the storage account, container, or role assignment.
set -euo pipefail

# ---- fill these ----
SUBSCRIPTION="Azure subscription 1 - gmail"      # the credits subscription
RG="rg-jarvis-mcp"
LOCATION="southcentralus"
ACR="${ACR_NAME:-acrjarvismcp}"                    # stable name; must be globally unique
ENVN="cae-jarvis-mcp"
APP="jarvis-trading-mcp"
KV_URL="https://kv-jarvis-lab2.vault.azure.net/"   # existing Key Vault
KV_SECRET="jarvis-trading-token"                    # secret holding the X-API-Token
# OAuth (landrycmd tenant) — set AFTER you register the app (leave blank for first deploy):
AUTH_CLIENT_ID="${AUTH_CLIENT_ID:-}"
AUTH_CLIENT_SECRET="${AUTH_CLIENT_SECRET:-}"
AUTH_TENANT_ID="${AUTH_TENANT_ID:-}"               # landrycmd / personal Default Directory tenant id
# Durable OAuth state (required whenever AUTH_CLIENT_ID is set). See docs/oauth-durable-storage.md
OAUTH_STORAGE_ACCOUNT="${OAUTH_STORAGE_ACCOUNT:-}"
OAUTH_STORAGE_CONTAINER="${OAUTH_STORAGE_CONTAINER:-oauth-state}"
OAUTH_STORAGE_ENCRYPTION_KEY="${OAUTH_STORAGE_ENCRYPTION_KEY:-}"
OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS="${OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS:-}"
# --------------------

# Rollback: set IMAGE_TAG to an image already in the registry. That skips the build.
if [ -n "${IMAGE_TAG:-}" ]; then
  TAG="$IMAGE_TAG"
else
  if [ -n "$(git status --porcelain)" ]; then
    echo "refusing to build from a dirty working tree; commit or set IMAGE_TAG to redeploy an existing image." >&2
    exit 1
  fi
  TAG="$(git rev-parse --short=12 HEAD)"
fi
IMAGE="$ACR.azurecr.io/$APP:$TAG"
# Unique suffix so a secret-only change still creates a new revision.
# The leading letter keeps the suffix valid when the git SHA starts with a digit.
REVISION_SUFFIX="r${TAG}-$(date +%s)"

# Fail CLOSED on half-set sign-in, before touching Azure. With an empty client secret the server's
# OAuth signing key would be derived from an empty string.
if [ -n "$AUTH_CLIENT_ID" ]; then
  if [ -z "${AUTH_CLIENT_SECRET//[[:space:]]/}" ]; then
    echo "AUTH_CLIENT_ID is set but AUTH_CLIENT_SECRET is empty; set both (or neither for the first deploy)." >&2
    exit 1
  fi
  if [ -z "${AUTH_TENANT_ID//[[:space:]]/}" ]; then
    echo "AUTH_CLIENT_ID is set but AUTH_TENANT_ID is empty; set it to the landrycmd tenant id." >&2
    exit 1
  fi
  if [ -z "${OAUTH_STORAGE_ACCOUNT//[[:space:]]/}" ]; then
    echo "AUTH_CLIENT_ID is set but OAUTH_STORAGE_ACCOUNT is empty; durable Blob storage is required." >&2
    exit 1
  fi
  if [ -z "${OAUTH_STORAGE_ENCRYPTION_KEY//[[:space:]]/}" ]; then
    echo "AUTH_CLIENT_ID is set but OAUTH_STORAGE_ENCRYPTION_KEY is empty; set the Fernet key." >&2
    exit 1
  fi
fi

az account set --subscription "$SUBSCRIPTION"
az group create -n "$RG" -l "$LOCATION" -o none
if ! az acr show -n "$ACR" -g "$RG" -o none 2>/dev/null; then
  az acr create -n "$ACR" -g "$RG" --sku Basic --admin-enabled true -o none
fi
if [ -z "${IMAGE_TAG:-}" ]; then
  az acr build -r "$ACR" -t "$APP:$TAG" .
elif ! az acr repository show -n "$ACR" --image "$APP:$TAG" -o none; then
  echo "IMAGE_TAG $TAG is not in registry $ACR; refusing to write secrets or update the app." >&2
  exit 1
fi

az containerapp env create -n "$ENVN" -g "$RG" -l "$LOCATION" -o none 2>/dev/null || true

# First create WITHOUT auth to obtain the FQDN. An existing app is not given an
# image-only revision here: that revision would start before auth and storage
# settings are applied. The later update sets image, env, and revision together.
if ! az containerapp show -n "$APP" -g "$RG" -o none 2>/dev/null; then
  az containerapp create -n "$APP" -g "$RG" --environment "$ENVN" \
    --image "$IMAGE" \
    --registry-server "$ACR.azurecr.io" \
    --ingress external --target-port 8080 \
    --min-replicas 1 --max-replicas 1 \
    --system-assigned \
    --env-vars \
      JARVIS_TRADING_API=https://trading.landrycmd.com \
      KEY_VAULT_URL="$KV_URL" \
      JARVIS_TOKEN_SECRET_NAME="$KV_SECRET" \
    -o none
fi

FQDN=$(az containerapp show -n "$APP" -g "$RG" --query properties.configuration.ingress.fqdn -o tsv)
echo "App URL: https://$FQDN   (redirect URI: https://$FQDN/auth/callback)"

# Grant the app's Managed Identity read access to the Key Vault secret
PID=$(az containerapp show -n "$APP" -g "$RG" --query identity.principalId -o tsv)
az keyvault set-policy --name "${KV_URL#https://}" --object-id "$PID" --secret-permissions get 2>/dev/null \
  || echo "NOTE: grant the MI '$PID' get access on secret '$KV_SECRET' (RBAC or access policy)."

ACR_USER=$(az acr credential show -n "$ACR" --query username -o tsv)
ACR_PASS=$(az acr credential show -n "$ACR" --query "passwords[0].value" -o tsv)
az containerapp registry set -n "$APP" -g "$RG" \
  --server "$ACR.azurecr.io" \
  --username "$ACR_USER" \
  --password "$ACR_PASS" \
  -o none

# `az containerapp update` does not take --secrets. Write secrets first, then one
# update sets image, env, and a new revision suffix so no revision starts
# half-configured and a secret-only change still rolls out.
# --set-env-vars merges. --replace-env-vars would drop KEY_VAULT_URL and JARVIS_*.
if [ -n "$AUTH_CLIENT_ID" ]; then
  SECRET_ARGS=(
    auth-client-secret="$AUTH_CLIENT_SECRET"
    oauth-enc-key="$OAUTH_STORAGE_ENCRYPTION_KEY"
  )
  if [ -n "${OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS//[[:space:]]/}" ]; then
    SECRET_ARGS+=(oauth-enc-prev="$OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS")
  fi
  az containerapp secret set -n "$APP" -g "$RG" --secrets "${SECRET_ARGS[@]}" -o none

  ENV_ARGS=(
    AUTH_CLIENT_ID="$AUTH_CLIENT_ID"
    AUTH_TENANT_ID="$AUTH_TENANT_ID"
    PUBLIC_BASE_URL="https://$FQDN"
    AUTH_CLIENT_SECRET=secretref:auth-client-secret
    OAUTH_STORAGE_ACCOUNT="$OAUTH_STORAGE_ACCOUNT"
    OAUTH_STORAGE_CONTAINER="$OAUTH_STORAGE_CONTAINER"
    OAUTH_REQUIRE_DURABLE_STORAGE=1
    OAUTH_STORAGE_ENCRYPTION_KEY=secretref:oauth-enc-key
  )
  if [ -n "${OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS//[[:space:]]/}" ]; then
    ENV_ARGS+=(OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS=secretref:oauth-enc-prev)
  fi
  UPDATE_ARGS=(
    --image "$IMAGE"
    --revision-suffix "$REVISION_SUFFIX"
    --set-env-vars "${ENV_ARGS[@]}"
  )
  if [ -z "${OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS//[[:space:]]/}" ]; then
    UPDATE_ARGS+=(--remove-env-vars OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS)
  fi
  az containerapp update -n "$APP" -g "$RG" "${UPDATE_ARGS[@]}" -o none
  if [ -z "${OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS//[[:space:]]/}" ]; then
    PREV_SECRET="$(az containerapp secret list -n "$APP" -g "$RG" \
      --query "[?name=='oauth-enc-prev'].name" -o tsv)"
    if [ -n "$PREV_SECRET" ]; then
      az containerapp secret remove -n "$APP" -g "$RG" \
        --secret-names oauth-enc-prev -o none
    fi
  fi
  echo "auth enabled; connect from Claude at https://$FQDN/mcp"
else
  az containerapp update -n "$APP" -g "$RG" \
    --image "$IMAGE" \
    --revision-suffix "$REVISION_SUFFIX" \
    -o none
  echo "NEXT: register the app in the landrycmd tenant with redirect https://$FQDN/auth/callback, then re-run with AUTH_* set."
fi
