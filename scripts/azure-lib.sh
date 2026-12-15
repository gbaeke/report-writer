# shellcheck shell=bash
# Shared by the azure-*.sh scripts: the environment (dev or prod), its resource group, az login and the outputs of
# its infrastructure deployment. See docs/azure.md.

# shellcheck source=scripts/lib.sh
source scripts/lib.sh

# the resource group's region, and so everything's except the model's (modelLocation in main.bicep). Sweden Central had
# no capacity for the cheapest PostgreSQL size (December 2026)
LOCATION="${LOCATION:-northeurope}"
# az containerapp and az durabletask are extensions: install them when first used, without a prompt (CI has no tty)
export AZURE_EXTENSION_USE_DYNAMIC_INSTALL=yes_without_prompt
# the GitHub repository whose workflows deploy (used by the scripts that source this file)
export REPO="${GITHUB_REPOSITORY:-gbaeke/report-writer}"

# use_env ENV: check the environment name, set ENV and RG
use_env() {
  ENV="${1:-}"
  case "$ENV" in
  dev | prod) ;;
  *)
    echo "usage: $0 dev|prod" >&2
    exit 2
    ;;
  esac
  RG="${AZURE_RESOURCE_GROUP:-rg-report-writer-$ENV}"
}

# az_login: exit unless az is installed and logged in; prints where this goes
az_login() {
  need az "https://learn.microsoft.com/cli/azure/install-azure-cli"
  local sub
  sub=$(az account show --query name -o tsv 2>/dev/null) || {
    echo "Not logged in: run az login" >&2
    exit 1
  }
  echo "Environment: $ENV, resource group $RG, subscription $sub"
}

# need_rg: exit unless the resource group exists (scripts/azure-bootstrap.sh creates it)
need_rg() {
  [ "$(az group exists -n "$RG")" = "true" ] || {
    echo "Resource group $RG does not exist: run scripts/azure-bootstrap.sh $ENV first" >&2
    exit 1
  }
}

# infra_output NAME: an output of the environment's infrastructure deployment (main.bicep)
infra_output() {
  az deployment group show -g "$RG" -n infra --query "properties.outputs.$1.value" -o tsv 2>/dev/null || {
    echo "No infrastructure in $RG yet: run scripts/azure-infra.sh $ENV first" >&2
    exit 1
  }
}

# me: the signed-in person (object id and user principal name), for local runs
me() {
  az ad signed-in-user show --query "[id, userPrincipalName]" -o tsv | paste -sd ' '
}
