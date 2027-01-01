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
ROTATE_OAUTH_KEY="${ROTATE_OAUTH_KEY:-}"
# --------------------

if [ -n "${OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS:-}" ]; then
  echo "do not pass OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS to deploy.sh; set ROTATE_OAUTH_KEY=1 and let deploy read the previous key from the live secret." >&2
  exit 1
fi
if [ -n "$ROTATE_OAUTH_KEY" ] && [ "$ROTATE_OAUTH_KEY" != "1" ]; then
  echo "ROTATE_OAUTH_KEY must be 1 when set." >&2
  exit 1
fi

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
  AUTH_CLIENT_SECRET="${AUTH_CLIENT_SECRET#"${AUTH_CLIENT_SECRET%%[![:space:]]*}"}"
  AUTH_CLIENT_SECRET="${AUTH_CLIENT_SECRET%"${AUTH_CLIENT_SECRET##*[![:space:]]}"}"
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
  OAUTH_STORAGE_ENCRYPTION_KEY="${OAUTH_STORAGE_ENCRYPTION_KEY#"${OAUTH_STORAGE_ENCRYPTION_KEY%%[![:space:]]*}"}"
  OAUTH_STORAGE_ENCRYPTION_KEY="${OAUTH_STORAGE_ENCRYPTION_KEY%"${OAUTH_STORAGE_ENCRYPTION_KEY##*[![:space:]]}"}"
  PYTHON_BIN=""
  if [ -x "$PWD/.venv/bin/python" ]; then
    PYTHON_BIN="$PWD/.venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="python3"
  else
    echo "python3 is required to validate OAUTH_STORAGE_ENCRYPTION_KEY." >&2
    exit 1
  fi
  if ! FERNET_KEY="$OAUTH_STORAGE_ENCRYPTION_KEY" "$PYTHON_BIN" -c '
import base64, os, sys
key = os.environ.get("FERNET_KEY", "")
try:
    raw = key.encode("ascii")
except UnicodeEncodeError:
    sys.exit(1)
try:
    from cryptography.fernet import Fernet
except ImportError:
    Fernet = None
if Fernet is not None:
    try:
        Fernet(raw)
    except (ValueError, TypeError):
        sys.exit(1)
    sys.exit(0)
# Match cryptography Fernet when it is not installed: url-safe alphabet,
# ASCII whitespace ignored, and exactly 32 bytes after decode.
compact = bytes(c for c in raw if c not in b" \t\n\r\v\f")
alphabet = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_="
if not compact or any(c not in alphabet for c in compact):
    sys.exit(1)
pad = b"=" * ((4 - (len(compact) % 4)) % 4)
try:
    decoded = base64.urlsafe_b64decode(compact + pad)
except Exception:
    sys.exit(1)
sys.exit(0 if len(decoded) == 32 else 1)
'; then
    echo "AUTH_CLIENT_ID is set but OAUTH_STORAGE_ENCRYPTION_KEY is not a valid Fernet key." >&2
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
  KEY_FP="$(printf '%s' "$OAUTH_STORAGE_ENCRYPTION_KEY" | sha256sum | cut -c1-12)"
  AUTH_FP="$(printf '%s' "$AUTH_CLIENT_SECRET" | sha256sum | cut -c1-12)"
  # Azure CLI documents Container Apps secret names as at most 20 characters.
  # oauth-<12 hex> is 18; auth-<12 hex> is 17.
  KEY_SECRET="oauth-${KEY_FP}"
  AUTH_SECRET="auth-${AUTH_FP}"

  LIVE_REV="$(az containerapp show -n "$APP" -g "$RG" \
    --query properties.latestReadyRevisionName -o tsv)"
  TRAFFIC_REV="$(az containerapp revision list -n "$APP" -g "$RG" \
    --query "[?properties.trafficWeight>\`0\`].name | [0]" -o tsv)"
  if [ -n "$TRAFFIC_REV" ]; then
    LIVE_REV="$TRAFFIC_REV"
  fi

  KEY_SECRETS=""
  LIVE_KEY_SECRET=""
  LIVE_PREV_SECRET=""
  REV_KEYS=""
  ACTIVE_REVISIONS="$(az containerapp revision list -n "$APP" -g "$RG" \
    --query "[?properties.active].name" -o tsv)"
  while IFS= read -r rev; do
    [ -z "$rev" ] && continue
    if ! REV_JSON="$(az containerapp revision show -n "$APP" -g "$RG" --revision "$rev" -o json 2>/dev/null)"; then
      echo "refusing to deploy: could not read revision $rev. Rerun: az containerapp revision show -n $APP -g $RG --revision $rev" >&2
      exit 1
    fi
    if ! REV_REFS="$(printf '%s' "$REV_JSON" | python3 -c '
import json, sys
doc = json.load(sys.stdin)
envs = (((doc.get("properties") or {}).get("template") or {}).get("containers") or [{}])[0].get("env") or []
key = ""
prev = ""
for item in envs:
    if item.get("name") == "OAUTH_STORAGE_ENCRYPTION_KEY" and item.get("secretRef"):
        key = item["secretRef"]
    if item.get("name") == "OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS" and item.get("secretRef"):
        prev = item["secretRef"]
print(key)
print(prev)
' 2>/dev/null)"; then
      echo "refusing to deploy: could not read the OAuth key secret for revision $rev." >&2
      exit 1
    fi
    KEY_REF="$(printf '%s\n' "$REV_REFS" | sed -n '1p')"
    PREV_REF="$(printf '%s\n' "$REV_REFS" | sed -n '2p')"
    if [ -n "$KEY_REF" ]; then
      if [ -z "$REV_KEYS" ]; then
        REV_KEYS="${rev} ${KEY_REF}"
      else
        REV_KEYS="${REV_KEYS}"$'\n'"${rev} ${KEY_REF}"
      fi
      if [ -z "$KEY_SECRETS" ]; then
        KEY_SECRETS="$KEY_REF"
      elif ! printf '%s\n' "$KEY_SECRETS" | grep -qx "$KEY_REF"; then
        KEY_SECRETS="${KEY_SECRETS}"$'\n'"${KEY_REF}"
      fi
      if [ "$rev" = "$LIVE_REV" ]; then
        LIVE_KEY_SECRET="$KEY_REF"
        LIVE_PREV_SECRET="$PREV_REF"
      fi
    fi
  done <<< "$ACTIVE_REVISIONS"

  offending_revisions() {
    local want="$1"
    local names=""
    local rev key_ref
    while IFS= read -r line; do
      [ -z "$line" ] && continue
      rev="${line%% *}"
      key_ref="${line#* }"
      if [ -n "$want" ] && [ "$key_ref" = "$want" ]; then
        continue
      fi
      if [ -z "$names" ]; then
        names="$rev"
      else
        names="${names}, ${rev}"
      fi
    done <<< "$REV_KEYS"
    printf '%s' "$names"
  }

  if [ "$ROTATE_OAUTH_KEY" = "1" ]; then
    KEY_COUNT="$(printf '%s\n' "$KEY_SECRETS" | sed '/^$/d' | wc -l)"
    if [ "$KEY_COUNT" -gt 1 ]; then
      echo "refusing to rotate: active revisions reference more than one OAuth key secret ($(offending_revisions "")); finish or roll back the earlier rotation first. If a rotation revision failed, deactivate it." >&2
      exit 1
    fi
    if [ -z "$LIVE_KEY_SECRET" ]; then
      echo "refusing to rotate: revision ${LIVE_REV:-unknown} serving traffic has no OAuth key secret." >&2
      exit 1
    fi
  elif [ -n "$LIVE_KEY_SECRET" ] && [ "$LIVE_KEY_SECRET" != "$KEY_SECRET" ]; then
    echo "refusing to deploy: the OAuth key changed on revision ${LIVE_REV}; set ROTATE_OAUTH_KEY=1 so the new revision can still read the previous key." >&2
    exit 1
  elif [ "$ROTATE_OAUTH_KEY" != "1" ]; then
    OFFENDING="$(offending_revisions "$KEY_SECRET")"
    if [ -n "$OFFENDING" ]; then
      echo "refusing to finish rotation: revision ${OFFENDING} still references a different OAuth key secret; finish the overlap first. If that revision failed, deactivate it." >&2
      exit 1
    fi
  fi

  EXISTING_SECRETS="$(az containerapp secret list -n "$APP" -g "$RG" --query "[].name" -o tsv)"
  SECRET_ARGS=()
  if ! printf '%s\n' "$EXISTING_SECRETS" | grep -qx "$KEY_SECRET"; then
    SECRET_ARGS+=("$KEY_SECRET=$OAUTH_STORAGE_ENCRYPTION_KEY")
  fi
  if ! printf '%s\n' "$EXISTING_SECRETS" | grep -qx "$AUTH_SECRET"; then
    SECRET_ARGS+=("$AUTH_SECRET=$AUTH_CLIENT_SECRET")
  fi
  if [ "${#SECRET_ARGS[@]}" -gt 0 ]; then
    az containerapp secret set -n "$APP" -g "$RG" --secrets "${SECRET_ARGS[@]}" -o none
  fi

  ENV_ARGS=(
    AUTH_CLIENT_ID="$AUTH_CLIENT_ID"
    AUTH_TENANT_ID="$AUTH_TENANT_ID"
    PUBLIC_BASE_URL="https://$FQDN"
    AUTH_CLIENT_SECRET="secretref:$AUTH_SECRET"
    OAUTH_STORAGE_ACCOUNT="$OAUTH_STORAGE_ACCOUNT"
    OAUTH_STORAGE_CONTAINER="$OAUTH_STORAGE_CONTAINER"
    OAUTH_REQUIRE_DURABLE_STORAGE=1
    OAUTH_STORAGE_ENCRYPTION_KEY="secretref:$KEY_SECRET"
  )
  if [ "$ROTATE_OAUTH_KEY" = "1" ]; then
    # A rerun with the same current key must keep the live previous reference.
    # Resetting it to the serving revision's current key would drop key A.
    if [ "$KEY_SECRET" = "$LIVE_KEY_SECRET" ] && [ -n "$LIVE_PREV_SECRET" ]; then
      ENV_ARGS+=(OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS="secretref:$LIVE_PREV_SECRET")
    elif [ "$KEY_SECRET" != "$LIVE_KEY_SECRET" ]; then
      ENV_ARGS+=(OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS="secretref:$LIVE_KEY_SECRET")
    fi
  fi
  UPDATE_ARGS=(
    --image "$IMAGE"
    --revision-suffix "$REVISION_SUFFIX"
    --set-env-vars "${ENV_ARGS[@]}"
  )
  if [ "$ROTATE_OAUTH_KEY" != "1" ] || { [ "$KEY_SECRET" = "$LIVE_KEY_SECRET" ] && [ -z "$LIVE_PREV_SECRET" ]; }; then
    UPDATE_ARGS+=(--remove-env-vars OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS)
  fi
  az containerapp update -n "$APP" -g "$RG" "${UPDATE_ARGS[@]}" -o none
  echo "auth enabled; connect from Claude at https://$FQDN/mcp"
  echo "Old fingerprint secrets stay until scripts/cleanup-oauth-key-secret.sh confirms no revision references them."
else
  az containerapp update -n "$APP" -g "$RG" \
    --image "$IMAGE" \
    --revision-suffix "$REVISION_SUFFIX" \
    -o none
  echo "NEXT: register the app in the landrycmd tenant with redirect https://$FQDN/auth/callback, then re-run with AUTH_* set."
fi
