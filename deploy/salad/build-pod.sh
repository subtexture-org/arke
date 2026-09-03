#!/usr/bin/env bash
# HISTORY ONLY (2026-09-03): buildah cannot run on RunPod pods (no user namespaces).
# Use build-pod-kaniko.sh. Kept so the v2 record stays readable.
# Runs ON the throwaway RunPod build pod, from /workspace/salad.
# Builds the salad-forge image with buildah (chroot isolation + vfs storage —
# the combination that works inside an unprivileged container) and pushes it
# to Docker Hub.
#
# Usage:
#   1. CIVITAI_TOKEN=<token> ./fetch-models.sh        (once; ~20GB, hash-verified)
#   2. DOCKERHUB_USER=<user> DOCKERHUB_TOKEN=<token> IMAGE_TAG=<user>/<repo>:v2-f27709a4 ./build-pod.sh
# Credentials arrive via environment for this one invocation; nothing persists
# past the pod, and the pod auto-terminates.
set -euo pipefail

: "${DOCKERHUB_USER:?}"; : "${DOCKERHUB_TOKEN:?}"; : "${IMAGE_TAG:?}"

command -v buildah >/dev/null || { apt-get update && apt-get install -y buildah; }

export BUILDAH_ISOLATION=chroot
STORE="--storage-driver=vfs"

buildah $STORE login --username "$DOCKERHUB_USER" --password-stdin docker.io <<<"$DOCKERHUB_TOKEN"

buildah $STORE bud --layers -t "docker.io/${IMAGE_TAG}" .

buildah $STORE push "docker.io/${IMAGE_TAG}"

echo "pushed docker.io/${IMAGE_TAG} ✓"
buildah $STORE logout docker.io
