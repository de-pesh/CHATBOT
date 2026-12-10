#!/usr/bin/env bash
# Builds the images and pushes them to Quay. Run on a machine with docker that can reach the registry.
#
#   docker login quay-quay-registry.apps.dda-desc-az1-01.desccii.local
#   ./openshift/build-push.sh v1                 # all of them
#   ./openshift/build-push.sh v1 chatbot-service # one: chatbot-service | frontend | tika
#
# The frontend has the API address baked in at build time: API_URL must be the chatbot-service route in 08-routes.yaml.
set -euo pipefail

TAG="${1:?usage: build-push.sh <image-tag> [chatbot-service|frontend|tika]}"
ONLY="${2:-all}"

REGISTRY="${REGISTRY:-quay-quay-registry.apps.dda-desc-az1-01.desccii.local/dda-desc}"
API_URL="${API_URL:-https://chatbot-api.apps.desc-bot.desc.local}"

# On a network with no internet, point these at internal mirrors (leave empty otherwise).
BASE_REGISTRY="${BASE_REGISTRY:-registry.access.redhat.com}"
PIP_INDEX_URL="${PIP_INDEX_URL:-}"
PIP_TRUSTED_HOST="${PIP_TRUSTED_HOST:-}"
NPM_REGISTRY="${NPM_REGISTRY:-}"
EPEL_RPM_URL="${EPEL_RPM_URL:-https://dl.fedoraproject.org/pub/epel/epel-release-latest-9.noarch.rpm}"
NODE_IMAGE="${NODE_IMAGE:-}"     # empty = the Dockerfile default (Red Hat UBI9 Node 20)
NGINX_IMAGE="${NGINX_IMAGE:-}"   # empty = the Dockerfile default (Red Hat UBI9 nginx)
TIKA_SOURCE="${TIKA_SOURCE:-apache/tika:4.0.0}"

cd "$(dirname "$0")/.."
want() { [ "$ONLY" = "all" ] || [ "$ONLY" = "$1" ]; }
build() {  # <name> <context> [extra docker build args...]
  local name="$1" ctx="$2"; shift 2
  echo "==> $REGISTRY/$name:$TAG"
  # OpenShift nodes are x86_64: a silently arm64 image dies with "exec format error".
  docker build --platform linux/amd64 -t "$REGISTRY/$name:$TAG" "$@" "$ctx"
  docker push "$REGISTRY/$name:$TAG"
}

# Merged service: HTTP API + ingest worker share one image.
if want chatbot-service; then
  args=(--build-arg BASE_REGISTRY="$BASE_REGISTRY" --build-arg EPEL_RPM_URL="$EPEL_RPM_URL" --build-arg OCR_MODE=optional)
  [ -n "$PIP_INDEX_URL" ]    && args+=(--build-arg PIP_INDEX_URL="$PIP_INDEX_URL")
  [ -n "$PIP_TRUSTED_HOST" ] && args+=(--build-arg PIP_TRUSTED_HOST="$PIP_TRUSTED_HOST")
  build chatbot-service chatbot-service "${args[@]}"
fi

if want frontend; then
  args=(--build-arg BASE_REGISTRY="$BASE_REGISTRY" --build-arg BUILD_SCRIPT=build:local --build-arg VITE_API_BASE_URL="$API_URL")
  [ -n "$NODE_IMAGE" ]   && args+=(--build-arg NODE_IMAGE="$NODE_IMAGE")
  [ -n "$NGINX_IMAGE" ]  && args+=(--build-arg NGINX_IMAGE="$NGINX_IMAGE")
  [ -n "$NPM_REGISTRY" ] && args+=(--build-arg NPM_REGISTRY="$NPM_REGISTRY")
  build chatbot-frontend FE "${args[@]}"
fi

# Tika is someone else's image: copy it into Quay so the cluster does not need internet.
# The tag is fixed (4.0.0), not $TAG: 09-deployment-tika.yaml refers to it by that.
if want tika; then
  echo "==> $REGISTRY/tika:4.0.0"
  docker pull --platform linux/amd64 "$TIKA_SOURCE"
  docker tag "$TIKA_SOURCE" "$REGISTRY/tika:4.0.0"
  docker push "$REGISTRY/tika:4.0.0"
fi

echo "Pushed tag $TAG.  Next:  ./openshift/deploy.sh $TAG"
