#!/usr/bin/env bash
# Deploy the app to an environment: push the image to its registry, then deploy infra/app.bicep (the web app and the
# workers, nothing else) with infra/env/<env>.app.bicepparam. The deploy-app workflow runs it; by hand it works the same.
#   scripts/azure-app.sh dev                         # builds the image from this checkout
#   IMAGE_SOURCE=report-writer:ci scripts/azure-app.sh prod   # an image built before (the workflow builds once)
#   TAG=20261214-abc1234 ...                         # the tag in the registry (default: time + commit)
#
# Sign-in: on when the environment has an app registration (scripts/azure-entra.sh). ENTRA_CLIENT_ID comes from the
# GitHub environment's variables in the workflow; by hand it is looked up by name. The session key (the only secret)
# is the one the running app has, so a deploy signs no one out; the first deploy with sign-in makes one.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/azure-lib.sh
source scripts/azure-lib.sh

use_env "${1:-}"
need docker
az_login
need_rg
TAG="${TAG:-$(date -u +%Y%m%d-%H%M%S)-$(git rev-parse --short HEAD)}"
registry=$(infra_output acrLoginServer)
export IMAGE="$registry/report-writer:$TAG" # read by the .bicepparam file

if [ -z "${IMAGE_SOURCE:-}" ]; then
  [ -z "$(git status --porcelain)" ] || echo "Note: uncommitted changes go into this image; its tag names HEAD."
  echo "== Build"
  docker build --platform linux/amd64 -t report-writer:local .
  IMAGE_SOURCE=report-writer:local
fi
echo "== Push $IMAGE"
docker tag "$IMAGE_SOURCE" "$IMAGE"
az acr login -n "$(infra_output acrName)" >/dev/null
docker push -q "$IMAGE"

if [ -z "${ENTRA_CLIENT_ID+x}" ]; then
  ENTRA_CLIENT_ID=$(az ad app list --display-name "Report Writer ($ENV)" --query "[0].appId" -o tsv 2>/dev/null || true)
fi
export ENTRA_CLIENT_ID
SESSION_SECRET=""
if [ -n "$ENTRA_CLIENT_ID" ]; then
  SESSION_SECRET=$(az containerapp secret show -g "$RG" -n report-writer --secret-name session-secret \
    --query value -o tsv 2>/dev/null || true)
  [ -n "$SESSION_SECRET" ] || SESSION_SECRET=$(openssl rand -base64 32)
  [ -z "${GITHUB_ACTIONS:-}" ] || echo "::add-mask::$SESSION_SECRET"
fi
export SESSION_SECRET

echo "== Apps (app.bicep, env/$ENV.app.bicepparam)"
url=$(az deployment group create -g "$RG" -n app -p "infra/env/$ENV.app.bicepparam" \
  --query properties.outputs.url.value -o tsv)

echo "== Waiting for $url/api/health"
wait_for 60 5 "The app" curl -fsS -o /dev/null "$url/api/health"
echo
echo "Running at $url"
[ -n "$ENTRA_CLIENT_ID" ] || echo "No sign-in (no app registration yet: scripts/azure-entra.sh $ENV): anyone with the URL gets in."
