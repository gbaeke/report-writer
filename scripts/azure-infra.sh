#!/usr/bin/env bash
# Create or update an environment's infrastructure: infra/main.bicep with infra/env/<env>.infra.bicepparam.
# The deploy-infra workflow runs it; by hand it works the same, as you.
#   scripts/azure-infra.sh dev
#   WHAT_IF=1 scripts/azure-infra.sh prod   # only show what would change
#   YES=1 scripts/azure-infra.sh dev        # do not ask for confirmation
#
# Who administers the environment (PostgreSQL admin, Key Vault secrets, scheduler dashboard): ADMIN_OBJECT_ID and
# ADMIN_NAME, by default you. Who may push images: DEPLOYER_PRINCIPAL_ID, by default you. The workflow sets all three
# from the GitHub environment's variables (scripts/azure-bootstrap.sh).
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/azure-lib.sh
source scripts/azure-lib.sh

use_env "${1:-}"
az_login
need_rg

if [ -z "${ADMIN_OBJECT_ID:-}" ]; then
  read -r ADMIN_OBJECT_ID ADMIN_NAME < <(me)
fi
if [ -z "${DEPLOYER_PRINCIPAL_ID:-}" ]; then
  DEPLOYER_PRINCIPAL_ID="$ADMIN_OBJECT_ID"
  DEPLOYER_PRINCIPAL_TYPE=User
fi
export ADMIN_OBJECT_ID ADMIN_NAME DEPLOYER_PRINCIPAL_ID DEPLOYER_PRINCIPAL_TYPE # read by the .bicepparam file

if [ -n "${WHAT_IF:-}" ]; then
  az deployment group what-if -g "$RG" -n infra -p "infra/env/$ENV.infra.bicepparam"
  exit 0
fi

confirm "Create or update the infrastructure of $ENV? This creates billable resources."
echo "== Infrastructure (main.bicep, env/$ENV.infra.bicepparam): takes 5 to 15 minutes the first time"
az deployment group create -g "$RG" -n infra -p "infra/env/$ENV.infra.bicepparam" -o none

echo
echo "Done. The app's address will be $(infra_output appUrl)"
echo "Scheduler dashboard: https://dashboard.durabletask.io/?endpoint=$(infra_output schedulerEndpoint)&taskhub=report-writer"
