#!/usr/bin/env bash
# Remove an environment: its resource group with all its data (database, runs, images), and its app registration.
# The GitHub environment stays; scripts/azure-bootstrap.sh sets it up again.
#   scripts/azure-down.sh dev
#   YES=1 scripts/azure-down.sh dev        # do not ask for confirmation
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/azure-lib.sh
source scripts/azure-lib.sh

use_env "${1:-}"
az_login
if [ "$(az group exists -n "$RG")" = "true" ]; then
  echo "Deletes resource group $RG with all its data, and the app registration \"Report Writer ($ENV)\". This cannot be undone."
  if [ -z "${YES:-}" ]; then
    read -r -p "Type the resource group name to confirm: " answer
    [ "$answer" = "$RG" ] || {
      echo "Not deleted."
      exit 1
    }
  fi
  openai=$(az cognitiveservices account list -g "$RG" --query "[0].name" -o tsv)
  echo "== Deleting $RG (takes several minutes)"
  az group delete -n "$RG" --yes
  if [ -n "$openai" ]; then
    # deleted Azure OpenAI accounts are kept for 48 hours under their name: purge it, so the environment can be created again
    az cognitiveservices account purge -l "$LOCATION" -g "$RG" -n "$openai" || true
  fi
else
  echo "Resource group $RG does not exist."
fi
app_id=$(az ad app list --display-name "Report Writer ($ENV)" --query "[0].appId" -o tsv 2>/dev/null || true)
if [ -n "$app_id" ]; then
  az ad app delete --id "$app_id"
  echo "Deleted app registration Report Writer ($ENV)"
fi
echo "Done."
