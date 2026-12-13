#!/usr/bin/env bash
# Runs on a throwaway RunPod pod whose image is the base the node image is built on
# (RUNBOOK rule 1). Builds a Dockerfile with bare kaniko and pushes the result.
# buildah and podman do not work on RunPod (no namespaces, no mknod). Base layers
# are pushed by reference, so the push is only the new layers.
#
#   DOCKERHUB_USER=<account> DOCKERHUB_TOKEN=<token> IMAGE_TAG=<account>/<image>:<tag> \
#   BASE_IMAGE=docker.io/<account>/<image>:<base tag> \
#     ./build-pod-kaniko.sh          # from /workspace/ctx holding the Dockerfile + files
#
# BASE_IMAGE is required by every Dockerfile here except the base `Dockerfile`.
set -euo pipefail
: "${DOCKERHUB_USER:?}"; : "${DOCKERHUB_TOKEN:?}"; : "${IMAGE_TAG:?}"
CTX="${CTX:-/workspace/ctx}"; DF="${DF:-Dockerfile.layered}"
if [ "$DF" != "Dockerfile" ]; then : "${BASE_IMAGE:?the image this Dockerfile builds on}"; fi
KANIKO_VERSION="${KANIKO_VERSION:-v1.23.2}"
CRANE_VERSION="${CRANE_VERSION:-v0.20.3}"

if [ ! -x /kaniko/executor ]; then
  cd /workspace
  curl -fsSL "https://github.com/google/go-containerregistry/releases/download/${CRANE_VERSION}/go-containerregistry_Linux_x86_64.tar.gz" | tar xz crane
  ./crane export "gcr.io/kaniko-project/executor:${KANIKO_VERSION}" - | tar -x -C /workspace kaniko/executor
  mkdir -p /kaniko && cp /workspace/kaniko/executor /kaniko/executor && chmod +x /kaniko/executor
fi
mkdir -p /kaniko/.docker
printf '{"auths":{"https://index.docker.io/v1/":{"auth":"%s"}}}' \
  "$(printf '%s:%s' "$DOCKERHUB_USER" "$DOCKERHUB_TOKEN" | base64 -w0)" > /kaniko/.docker/config.json
chmod 600 /kaniko/.docker/config.json

echo "kaniko: building ${IMAGE_TAG} from ${CTX}/${DF}"
DOCKER_CONFIG=/kaniko/.docker /kaniko/executor \
  --dockerfile="${CTX}/${DF}" --context="dir://${CTX}" \
  --destination="docker.io/${IMAGE_TAG}" \
  ${BASE_IMAGE:+--build-arg "BASE_IMAGE=${BASE_IMAGE}"} \
  --snapshot-mode=redo --compressed-caching=false \
  --ignore-path=/workspace --ignore-path=/kaniko --ignore-path=/root/.ssh --ignore-path=/tmp \
  --verbosity=info
rm -f /kaniko/.docker/config.json
echo "PUSHED docker.io/${IMAGE_TAG}"
