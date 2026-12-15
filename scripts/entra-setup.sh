#!/usr/bin/env bash
# Entra ID sign-in for this app, in the tenant `az` is signed in to. Safe to run again: it updates what exists.
#
#   scripts/entra-setup.sh <admin UPN> [app URL ...]       default URLs: http://localhost:8306 http://localhost:5173
#   NEW_SECRET=1 scripts/entra-setup.sh <admin UPN>          also replace the client secret in .env
#
# What it sets up (Entra and OAuth best practices):
#   - one app registration, single tenant (AzureADMyOrg), web platform: a confidential client that signs in with the
#     authorization code flow + PKCE. No implicit grant, no API permissions (only openid/profile, no admin consent).
#   - redirect URIs <url>/auth/callback and post-sign-out page <url>/auth/signed-out, exact, per app URL
#   - the app role Reports.Admin (in the ID token's `roles` claim), assigned to the given user. Everyone else in the
#     tenant can sign in as a normal user.
#   - a client secret valid for 180 days, written into .env (never printed).
#   - On Azure (scripts/azure-entra.sh sets ENTRA_MANAGED_IDENTITY to the app identity's principal id): no secret at
#     all. A federated credential lets that managed identity sign the app in instead, and .env is left alone.
set -euo pipefail
cd "$(dirname "$0")/.."

admin_upn="${1:?usage: $0 <admin UPN> [app URL ...]}"
shift
urls=("$@")
[ ${#urls[@]} -gt 0 ] || urls=(http://localhost:8306 http://localhost:5173)
name="${ENTRA_APP_NAME:-Report Writer (local)}"
role_value="Reports.Admin"

tenant_id=$(az account show --query tenantId -o tsv)
echo "Tenant: $(az account show --query tenantDefaultDomain -o tsv) ($tenant_id)"

app_id=$(az ad app list --display-name "$name" --query "[0].appId" -o tsv)
role_id=""
if [ -n "$app_id" ]; then
  role_id=$(az ad app show --id "$app_id" --query "appRoles[?value=='$role_value'].id | [0]" -o tsv)
fi
[ -n "$role_id" ] || role_id=$(python3 -c "import uuid; print(uuid.uuid4())")

roles_file=$(mktemp)
trap 'rm -f "$roles_file"' EXIT
cat >"$roles_file" <<EOF
[{"allowedMemberTypes": ["User"], "description": "Sees and manages every report run, and edits report definitions.",
  "displayName": "Report Writer admin", "id": "$role_id", "isEnabled": true, "value": "$role_value"}]
EOF

redirects=()
for url in "${urls[@]}"; do
  redirects+=("${url%/}/auth/callback" "${url%/}/auth/signed-out")
done

if [ -z "$app_id" ]; then
  app_id=$(az ad app create --display-name "$name" --sign-in-audience AzureADMyOrg \
    --web-redirect-uris "${redirects[@]}" --app-roles "@$roles_file" \
    --enable-id-token-issuance false --enable-access-token-issuance false --query appId -o tsv)
  echo "Created app registration '$name' ($app_id)"
else
  az ad app update --id "$app_id" --web-redirect-uris "${redirects[@]}" --app-roles "@$roles_file" \
    --enable-id-token-issuance false --enable-access-token-issuance false
  echo "Updated app registration '$name' ($app_id)"
fi

sp_id=$(az ad sp list --filter "appId eq '$app_id'" --query "[0].id" -o tsv)
if [ -z "$sp_id" ]; then
  sp_id=$(az ad sp create --id "$app_id" --query id -o tsv)
  echo "Created its enterprise application ($sp_id)"
fi

admin_id=$(az ad user show --id "$admin_upn" --query id -o tsv)
assigned=$(az rest --method get \
  --url "https://graph.microsoft.com/v1.0/servicePrincipals/$sp_id/appRoleAssignedTo" \
  --query "value[?principalId=='$admin_id' && appRoleId=='$role_id'] | length(@)" -o tsv)
if [ "$assigned" = "0" ]; then
  # a new service principal can take a few seconds to replicate
  for _ in 1 2 3 4 5 6; do
    if az rest --method post --url "https://graph.microsoft.com/v1.0/servicePrincipals/$sp_id/appRoleAssignedTo" \
      --body "{\"principalId\": \"$admin_id\", \"resourceId\": \"$sp_id\", \"appRoleId\": \"$role_id\"}" \
      --output none 2>/dev/null; then
      echo "Assigned $role_value to $admin_upn"
      break
    fi
    sleep 5
  done
else
  echo "$admin_upn already has $role_value"
fi

if [ -n "${ENTRA_MANAGED_IDENTITY:-}" ]; then
  if [ -z "$(az ad app federated-credential list --id "$app_id" --query "[?subject=='$ENTRA_MANAGED_IDENTITY'].name" -o tsv)" ]; then
    az ad app federated-credential create --id "$app_id" --parameters "{\"name\": \"mi-$ENTRA_MANAGED_IDENTITY\",
      \"issuer\": \"https://login.microsoftonline.com/$tenant_id/v2.0\", \"subject\": \"$ENTRA_MANAGED_IDENTITY\",
      \"audiences\": [\"api://AzureADTokenExchange\"], \"description\": \"The app's managed identity signs it in\"}" -o none
    echo "The managed identity $ENTRA_MANAGED_IDENTITY signs the app in (federated credential, no secret)"
  fi
  echo "ENTRA_CLIENT_ID=$app_id"
  exit 0
fi

[ -f .env ] || cp .env.example .env
current_secret=$(sed -n 's/^ENTRA_CLIENT_SECRET=//p' .env)
secret=""
if [ -z "$current_secret" ] || [ -n "${NEW_SECRET:-}" ]; then
  secret=$(az ad app credential reset --id "$app_id" --append --display-name "local $(date +%F)" \
    --end-date "$(date -d '+180 days' +%F)" --query password -o tsv 2>/dev/null)
  echo "New client secret (valid 180 days) written to .env"
fi

# write the settings into .env without echoing the secrets (they travel through the environment, not argv)
ENTRA_TENANT_ID="$tenant_id" ENTRA_CLIENT_ID="$app_id" NEW_CLIENT_SECRET="$secret" python3 - <<'PY'
import os, re, secrets
from pathlib import Path

env = Path(".env")
text = env.read_text()
values = {"ENTRA_TENANT_ID": os.environ["ENTRA_TENANT_ID"], "ENTRA_CLIENT_ID": os.environ["ENTRA_CLIENT_ID"]}
if os.environ["NEW_CLIENT_SECRET"]:
    values["ENTRA_CLIENT_SECRET"] = os.environ["NEW_CLIENT_SECRET"]
if not re.search(r"^SESSION_SECRET=.+$", text, re.MULTILINE):
    values["SESSION_SECRET"] = secrets.token_urlsafe(32)  # changing it signs everyone out
for key, value in values.items():
    line = f"{key}={value}"
    if re.search(rf"^#?\s*{key}=.*$", text, re.MULTILINE):
        text = re.sub(rf"^#?\s*{key}=.*$", lambda _: line, text, count=1, flags=re.MULTILINE)
    else:
        text += f"\n{line}\n"
env.write_text(text)
env.chmod(0o600)
PY
echo "Sign-in is on: ENTRA_TENANT_ID, ENTRA_CLIENT_ID, ENTRA_CLIENT_SECRET and SESSION_SECRET are in .env"
