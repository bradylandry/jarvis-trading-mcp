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
ACR="acrjarvismcp$RANDOM"                          # must be globally unique, lowercase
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

IMAGE="$ACR.azurecr.io/$APP:latest"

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
az acr create -n "$ACR" -g "$RG" --sku Basic --admin-enabled true -o none
az acr build -r "$ACR" -t "$APP:latest" .

az containerapp env create -n "$ENVN" -g "$RG" -l "$LOCATION" -o none 2>/dev/null || true

# First create/update WITHOUT auth to obtain the FQDN, then re-run with AUTH_* set.
# An existing app is updated with --image so the new build rolls out. update without
# --replace-env-vars keeps the current environment.
if az containerapp show -n "$APP" -g "$RG" -o none 2>/dev/null; then
  az containerapp update -n "$APP" -g "$RG" --image "$IMAGE" -o none
else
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

# Once the app is registered in the landrycmd tenant, re-run this block with AUTH_* set.
# `az containerapp update` does not take --secrets. Write secrets first, then merge env
# with --set-env-vars. Do not use --replace-env-vars: that flag replaces the whole env
# list and would drop KEY_VAULT_URL, JARVIS_*, and the durable OAuth storage settings.
if [ -n "$AUTH_CLIENT_ID" ]; then
  SECRET_ARGS=(
    auth-client-secret="$AUTH_CLIENT_SECRET"
    oauth-storage-encryption-key="$OAUTH_STORAGE_ENCRYPTION_KEY"
  )
  if [ -n "${OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS//[[:space:]]/}" ]; then
    SECRET_ARGS+=(oauth-storage-encryption-key-previous="$OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS")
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
    OAUTH_STORAGE_ENCRYPTION_KEY=secretref:oauth-storage-encryption-key
  )
  if [ -n "${OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS//[[:space:]]/}" ]; then
    ENV_ARGS+=(OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS=secretref:oauth-storage-encryption-key-previous)
  fi
  az containerapp update -n "$APP" -g "$RG" \
    --image "$IMAGE" \
    --set-env-vars "${ENV_ARGS[@]}" \
    -o none
  echo "auth enabled; connect from Claude at https://$FQDN/mcp"
else
  echo "NEXT: register the app in the landrycmd tenant with redirect https://$FQDN/auth/callback, then re-run with AUTH_* set."
fi
