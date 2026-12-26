#!/usr/bin/env bash
# Creates a salad-forge container group through SaladCloud's public API.
#
# No Container Gateway: the node joins the tailnet on boot and Arke finds it there
# (arke.discovery). Nothing about the group is reachable from the public internet.
# Salad's startup probe calls the node's own /healthz, which answers 200 only once
# Forge is up.
#
# Usage (every value comes from the environment; none has a default that names an
# account, organization, project or image):
#   SALAD_API_KEY=<key> SALAD_ORG=<organization> SALAD_PROJECT=<project> \
#   DOCKERHUB_USER=<account> DOCKERHUB_TOKEN=<token> \
#   TS_AUTHKEY=<tag-scoped ephemeral reusable key> FORGE_API_AUTH=forge:<secret> \
#   GROUP_NAME=<group> IMAGE=docker.io/<account>/<image>:<tag> \
#   GPU_CLASSES='["<id>","<id>"]' TS_TAG=tag:forge,tag:forge-<class> \
#   REPLICAS=5 PRIORITY=low ./deploy-salad.sh
#
# Make one group per speed class, each advertising its class tag, so Arke's
# max_batch_by_tag can limit each class to what it has been measured to hold.
# GPU class ids and prices come from Salad's gpu-classes API for the organization.
# Salad counts replicas against an organization quota across all groups, running
# or not.
set -euo pipefail

: "${SALAD_API_KEY:?}"; : "${SALAD_ORG:?}"; : "${SALAD_PROJECT:?}"
: "${DOCKERHUB_USER:?}"; : "${DOCKERHUB_TOKEN:?}"
: "${TS_AUTHKEY:?}"; : "${FORGE_API_AUTH:?}"
: "${GROUP_NAME:?}"; : "${IMAGE:?}"; : "${GPU_CLASSES:?JSON list of gpu class ids}"
REPLICAS="${REPLICAS:-5}"; PRIORITY="${PRIORITY:-low}"; TS_TAG="${TS_TAG:-tag:forge}"
MEMORY_MB="${MEMORY_MB:-16384}"   # system memory per machine; too little makes a large checkpoint swap
# The path to a Salad node can drop packets well under Tailscale's default tun MTU
# of 1280, so every response larger than one packet is lost while small ones
# arrive. 1150 leaves margin; tailscaled reads this variable.
TS_DEBUG_MTU="${TS_DEBUG_MTU:-1150}"
# Credentials go into the JSON body below as strings; escape any quote or backslash.
jesc() { python3 -c 'import json,sys; print(json.dumps(sys.argv[1])[1:-1])' "$1"; }
TS_AUTHKEY="$(jesc "$TS_AUTHKEY")"; FORGE_API_AUTH="$(jesc "$FORGE_API_AUTH")"
DOCKERHUB_TOKEN="$(jesc "$DOCKERHUB_TOKEN")"
# Patching a group later: Salad's merge-patch replaces
# container.environment_variables as a whole. Send all four keys every time, or
# the entrypoint stops on a missing FORGE_API_AUTH.
API="https://api.salad.com/api/public/organizations/${SALAD_ORG}/projects/${SALAD_PROJECT}/containers"

curl -sS -X POST "$API" \
  -H "Salad-Api-Key: ${SALAD_API_KEY}" \
  -H "Content-Type: application/json" \
  -d @- <<JSON
{
  "name": "${GROUP_NAME}",
  "display_name": "${GROUP_NAME}",
  "container": {
    "image": "${IMAGE}",
    "image_caching": true,
    "resources": {
      "cpu": 8,
      "memory": ${MEMORY_MB},
      "shm_size": 64,
      "gpu_classes": ${GPU_CLASSES}
    },
    "priority": "${PRIORITY}",
    "environment_variables": {
      "TS_AUTHKEY": "${TS_AUTHKEY}",
      "TS_TAG": "${TS_TAG}",
      "FORGE_API_AUTH": "${FORGE_API_AUTH}",
      "TS_DEBUG_MTU": "${TS_DEBUG_MTU}"
    },
    "registry_authentication": {
      "basic": { "username": "${DOCKERHUB_USER}", "password": "${DOCKERHUB_TOKEN}" }
    }
  },
  "autostart_policy": true,
  "restart_policy": "always",
  "replicas": ${REPLICAS},
  "liveness_probe": {
    "http": { "path": "/healthz", "port": 8000, "scheme": "http", "headers": [] },
    "initial_delay_seconds": 60, "period_seconds": 30, "timeout_seconds": 10,
    "success_threshold": 1, "failure_threshold": 5
  },
  "startup_probe": {
    "http": { "path": "/healthz", "port": 8000, "scheme": "http", "headers": [] },
    "initial_delay_seconds": 60,
    "period_seconds": 30,
    "timeout_seconds": 10,
    "failure_threshold": 20,
    "success_threshold": 1
  }
}
JSON
echo
echo "created; watch \`tailscale status\` for forge-* peers, and discovered in Arke's /arke/health"
