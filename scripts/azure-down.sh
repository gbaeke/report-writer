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
  read -r openai openai_region < <(az cognitiveservices account list -g "$RG" --query "[0].[name, location]" -o tsv | paste -sd ' ') || true
  # a deleted workspace keeps its name and region for 14 days, unless it is deleted with --force
  for logs in $(az monitor log-analytics workspace list -g "$RG" --query "[].name" -o tsv); do
    az monitor log-analytics workspace delete -g "$RG" -n "$logs" --force --yes -o none
  done
  echo "== Deleting $RG (takes several minutes)"
  az group delete -n "$RG" --yes
  if [ -n "${openai:-}" ] && [ "$openai" != "None" ]; then
    # a deleted Azure OpenAI account keeps its name and quota for 48 hours: purge it, so the environment can come back
    az cognitiveservices account purge -l "$openai_region" -g "$RG" -n "$openai"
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
