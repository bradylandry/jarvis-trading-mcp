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
  KEY_TAG="$(printf '%s' "$TAG" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9' '-')"
  KEY_TAG="${KEY_TAG#-}"
  KEY_TAG="${KEY_TAG%-}"
  KEY_SECRET="oauth-enc-key-${KEY_TAG}"
  if [ "${#KEY_SECRET}" -gt 63 ] || ! [[ "$KEY_SECRET" =~ ^[a-z][a-z0-9-]*[a-z0-9]$ ]]; then
    echo "refusing to deploy: versioned key secret name '$KEY_SECRET' is not a valid Container Apps secret name." >&2
    exit 1
  fi

  ACTIVE_REFS=""
  LIVE_KEY_SECRET=""
  ACTIVE_REVISIONS="$(az containerapp revision list -n "$APP" -g "$RG" \
    --query "[?properties.active].name" -o tsv)"
  while IFS= read -r rev; do
    [ -z "$rev" ] && continue
    REV_JSON="$(az containerapp revision show -n "$APP" -g "$RG" --revision "$rev" -o json)"
    REV_REFS="$(printf '%s' "$REV_JSON" | python3 -c '
import json, sys
doc = json.load(sys.stdin)
envs = (((doc.get("properties") or {}).get("template") or {}).get("containers") or [{}])[0].get("env") or []
for item in envs:
    ref = item.get("secretRef")
    if ref:
        print(ref)
')"
    KEY_REF="$(printf '%s' "$REV_JSON" | python3 -c '
import json, sys
doc = json.load(sys.stdin)
envs = (((doc.get("properties") or {}).get("template") or {}).get("containers") or [{}])[0].get("env") or []
for item in envs:
    if item.get("name") == "OAUTH_STORAGE_ENCRYPTION_KEY" and item.get("secretRef"):
        print(item["secretRef"])
')"
    ACTIVE_REFS="${ACTIVE_REFS}"$'\n'"${REV_REFS}"
    if [ -n "$KEY_REF" ]; then
      LIVE_KEY_SECRET="$KEY_REF"
    fi
  done <<< "$ACTIVE_REVISIONS"

  if printf '%s\n' "$ACTIVE_REFS" | grep -qx "$KEY_SECRET"; then
    echo "refusing to deploy: secret $KEY_SECRET is referenced by an active revision; use a new image tag." >&2
    exit 1
  fi

  SECRET_ARGS=("$KEY_SECRET=$OAUTH_STORAGE_ENCRYPTION_KEY")
  if ! printf '%s\n' "$ACTIVE_REFS" | grep -qx "auth-client-secret"; then
    SECRET_ARGS+=(auth-client-secret="$AUTH_CLIENT_SECRET")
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
    OAUTH_STORAGE_ENCRYPTION_KEY="secretref:$KEY_SECRET"
  )
  if [ -n "${OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS//[[:space:]]/}" ]; then
    if [ -z "$LIVE_KEY_SECRET" ]; then
      echo "refusing to rotate: no active revision references a current OAuth key secret." >&2
      exit 1
    fi
    ENV_ARGS+=(OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS="secretref:$LIVE_KEY_SECRET")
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
  echo "auth enabled; connect from Claude at https://$FQDN/mcp"
  echo "Old versioned key secrets stay until scripts/cleanup-oauth-key-secret.sh confirms no active revision references them."
else
  az containerapp update -n "$APP" -g "$RG" \
    --image "$IMAGE" \
    --revision-suffix "$REVISION_SUFFIX" \
    -o none
  echo "NEXT: register the app in the landrycmd tenant with redirect https://$FQDN/auth/callback, then re-run with AUTH_* set."
fi
