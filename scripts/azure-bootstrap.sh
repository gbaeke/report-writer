#!/usr/bin/env bash
# Once per environment, by a person with Owner on the subscription: what the deploy workflows need before they can run.
#   scripts/azure-bootstrap.sh dev
#   scripts/azure-bootstrap.sh prod        # prod's GitHub environment also gets a required reviewer: you
#
# It creates or updates (safe to run again):
#   - the resource providers this app uses (registered once per subscription)
#   - the resource group rg-report-writer-<env>
#   - id-github-deploy in that group: the identity GitHub Actions signs in as. No secret: a federated credential trusts
#     tokens GitHub issues to jobs of this repository that run in the GitHub environment <env>. It is Owner of the
#     resource group only (Bicep creates role assignments), nothing outside it.
#   - the GitHub environment <env>: deployments from main only, for prod a required reviewer, and the ids the
#     workflows read (AZURE_CLIENT_ID, AZURE_TENANT_ID, AZURE_SUBSCRIPTION_ID, ADMIN_OBJECT_ID, ADMIN_NAME,
#     DEPLOYER_PRINCIPAL_ID). None is a credential, but they are stored as secrets: GitHub masks those in the logs,
#     which are public for a public repository. For prod also the repository variable DEPLOY_PROD=true: the workflows
#     skip their prod jobs until it is set.
#
# Then: scripts/azure-infra.sh <env>, scripts/azure-entra.sh <env>, scripts/azure-app.sh <env> (docs/azure.md).
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/azure-lib.sh
source scripts/azure-lib.sh

use_env "${1:-}"
need gh "https://cli.github.com"
az_login
echo "Region: $LOCATION, GitHub repository: $REPO"
confirm "Create or update the resource group, the deploy identity and the GitHub environment?"

echo "== Resource providers"
for ns in Microsoft.App Microsoft.ContainerRegistry Microsoft.DBforPostgreSQL Microsoft.DurableTask \
  Microsoft.CognitiveServices Microsoft.KeyVault Microsoft.OperationalInsights Microsoft.ManagedIdentity; do
  az provider register -n "$ns" --wait -o none
done

echo "== Resource group $RG"
az group create -n "$RG" -l "$LOCATION" --tags app=report-writer "environment=$ENV" -o none

echo "== Deploy identity for GitHub Actions"
az identity create -g "$RG" -n id-github-deploy -l "$LOCATION" -o none
read -r client_id principal_id < <(az identity show -g "$RG" -n id-github-deploy --query "[clientId, principalId]" -o tsv | paste -sd ' ')
# GitHub's token names the repository by name (repo:owner/name:...) or, for newer repositories, with immutable ids
# (repo:owner@<owner id>/name@<repo id>:...), which survive renames. Trust both forms.
read -r owner_id repo_id < <(gh api "repos/$REPO" --jq '"\(.owner.id) \(.id)"')
n=0
for subject in "repo:$REPO:environment:$ENV" "repo:${REPO%/*}@$owner_id/${REPO#*/}@$repo_id:environment:$ENV"; do
  n=$((n + 1))
  if [ -z "$(az identity federated-credential list -g "$RG" --identity-name id-github-deploy --query "[?subject=='$subject'].name" -o tsv)" ]; then
    az identity federated-credential create -g "$RG" --identity-name id-github-deploy -n "github-$ENV-$n" \
      --issuer https://token.actions.githubusercontent.com --subject "$subject" --audiences api://AzureADTokenExchange -o none
  fi
done
rg_id=$(az group show -n "$RG" --query id -o tsv)
if [ -z "$(az role assignment list --assignee "$principal_id" --scope "$rg_id" --role Owner --query "[].id" -o tsv)" ]; then
  # a new identity can take a few seconds to replicate
  wait_for 12 5 "the deploy identity" az role assignment create --assignee-object-id "$principal_id" \
    --assignee-principal-type ServicePrincipal --role Owner --scope "$rg_id" -o none
fi

echo "== GitHub environment $ENV"
if [ "$ENV" = "prod" ]; then
  reviewer=$(gh api user --jq .id)
  body="{\"reviewers\": [{\"type\": \"User\", \"id\": $reviewer}], \"deployment_branch_policy\": {\"protected_branches\": false, \"custom_branch_policies\": true}}"
else
  body='{"deployment_branch_policy": {"protected_branches": false, "custom_branch_policies": true}}'
fi
gh api -X PUT "repos/$REPO/environments/$ENV" --input - <<<"$body" >/dev/null
if ! gh api "repos/$REPO/environments/$ENV/deployment-branch-policies" --jq '.branch_policies[].name' | grep -qx main; then
  gh api -X POST "repos/$REPO/environments/$ENV/deployment-branch-policies" -f name=main -f type=branch >/dev/null
fi

read -r admin_id admin_name < <(me)
# ids and your sign-in name, not credentials; stored as secrets because GitHub masks those in the logs, and the logs
# of a public repository are public
set_secret() { gh secret set "$1" --env "$ENV" --repo "$REPO" --body "$2"; }
set_secret AZURE_CLIENT_ID "$client_id"
set_secret AZURE_TENANT_ID "$(az account show --query tenantId -o tsv)"
set_secret AZURE_SUBSCRIPTION_ID "$(az account show --query id -o tsv)"
set_secret DEPLOYER_PRINCIPAL_ID "$principal_id"
set_secret ADMIN_OBJECT_ID "$admin_id"
set_secret ADMIN_NAME "$admin_name"
if [ "$ENV" = "prod" ]; then
  # a repository variable: the workflows' prod jobs run only once prod exists
  gh variable set DEPLOY_PROD --repo "$REPO" --body true
fi

echo
echo "Done. Next: scripts/azure-infra.sh $ENV"
