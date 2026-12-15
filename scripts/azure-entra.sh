#!/usr/bin/env bash
# Sign-in for an environment: its Entra app registration "Report Writer (<env>)", once its infrastructure exists.
# A person runs it (it changes Entra ID, which the deploy identity may not); safe to run again.
#   scripts/azure-entra.sh dev [admin UPN]       # admin: who gets the Reports.Admin role; default you
#
# The app registration trusts the environment's managed identity (a federated credential), so no client secret exists.
# Its redirect URI is the app's address, known from the infrastructure before the app is deployed. The client id goes
# into the GitHub environment's secrets (masked, not a credential); the next scripts/azure-app.sh deploy turns sign-in on.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/azure-lib.sh
source scripts/azure-lib.sh

use_env "${1:-}"
az_login
need_rg
admin_upn="${2:-$(az ad signed-in-user show --query userPrincipalName -o tsv)}"
url=$(infra_output appUrl)

client_id=$(ENTRA_APP_NAME="Report Writer ($ENV)" ENTRA_MANAGED_IDENTITY="$(infra_output identityPrincipalId)" \
  scripts/entra-setup.sh "$admin_upn" "$url" | tee /dev/stderr | sed -n 's/^ENTRA_CLIENT_ID=//p')

if command -v gh >/dev/null; then
  gh secret set ENTRA_CLIENT_ID --env "$ENV" --repo "$REPO" --body "$client_id"
  echo "GitHub environment $ENV: ENTRA_CLIENT_ID set"
fi
echo
echo "Sign-in is on from the next deploy: scripts/azure-app.sh $ENV (or the deploy-app workflow)"
