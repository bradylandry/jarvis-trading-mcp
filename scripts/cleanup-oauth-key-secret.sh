#!/usr/bin/env bash
# Remove one fingerprint secret after no revision, active or inactive, references it.
# Usage: scripts/cleanup-oauth-key-secret.sh oauth-enc-key-<12 hex>
#        scripts/cleanup-oauth-key-secret.sh auth-client-secret-<12 hex>
set -euo pipefail

SECRET_NAME="${1:-}"
RG="${RG:-rg-jarvis-mcp}"
APP="${APP:-jarvis-trading-mcp}"
SUBSCRIPTION="${SUBSCRIPTION:-Azure subscription 1 - gmail}"

if [ -z "$SECRET_NAME" ]; then
  echo "usage: $0 oauth-enc-key-<12 hex>|auth-client-secret-<12 hex>" >&2
  exit 1
fi
if ! [[ "$SECRET_NAME" =~ ^oauth-enc-key-[0-9a-f]{12}$ ]] \
  && ! [[ "$SECRET_NAME" =~ ^auth-client-secret-[0-9a-f]{12}$ ]]; then
  echo "refusing to remove $SECRET_NAME: name must be oauth-enc-key-<12 hex> or auth-client-secret-<12 hex>." >&2
  exit 1
fi

az account set --subscription "$SUBSCRIPTION"

REVISIONS="$(az containerapp revision list -n "$APP" -g "$RG" --all \
  --query "[].name" -o tsv)"
while IFS= read -r rev; do
  [ -z "$rev" ] && continue
  REV_REFS="$(az containerapp revision show -n "$APP" -g "$RG" --revision "$rev" -o json \
    | python3 -c '
import json, sys
doc = json.load(sys.stdin)
envs = (((doc.get("properties") or {}).get("template") or {}).get("containers") or [{}])[0].get("env") or []
for item in envs:
    ref = item.get("secretRef")
    if ref:
        print(ref)
')"
  if printf '%s\n' "$REV_REFS" | grep -qx "$SECRET_NAME"; then
    echo "refusing to remove $SECRET_NAME: revision $rev still references it." >&2
    exit 1
  fi
done <<< "$REVISIONS"

az containerapp secret remove -n "$APP" -g "$RG" --secret-names "$SECRET_NAME" -o none
echo "removed $SECRET_NAME"
