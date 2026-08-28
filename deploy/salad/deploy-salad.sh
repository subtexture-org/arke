#!/usr/bin/env bash
# Creates the salad-forge container group via SaladCloud's public API.
#
# Usage:
#   SALAD_API_KEY=<key> SALAD_ORG=<org-name> SALAD_PROJECT=<project-name> \
#   DOCKERHUB_USER=<user> DOCKERHUB_TOKEN=<token> ./deploy-salad.sh
#
# All credentials via environment for this one invocation. The Docker Hub
# credential is used once by Salad to copy the image into their own registry.
set -euo pipefail

: "${SALAD_API_KEY:?}"; : "${SALAD_ORG:?}"; : "${SALAD_PROJECT:?}"
: "${DOCKERHUB_USER:?}"; : "${DOCKERHUB_TOKEN:?}"

API="https://api.salad.com/api/public/organizations/${SALAD_ORG}/projects/${SALAD_PROJECT}/containers"

curl -sS -X POST "$API" \
  -H "Salad-Api-Key: ${SALAD_API_KEY}" \
  -H "Content-Type: application/json" \
  -d @- <<JSON
{
  "name": "salad-forge-1",
  "display_name": "salad-forge-1",
  "container": {
    "image": "docker.io/goodlux/salad-forge:v2-f27709a4",
    "resources": {
      "cpu": 8,
      "memory": 16384,
      "gpu_classes": [
        "ed563892-aacd-40f5-80b7-90c9be6c759b",
        "a5db5c50-cbcb-4596-ae80-6a0c8090d80f"
      ]
    },
    "priority": "batch",
    "registry_authentication": {
      "basic": { "username": "${DOCKERHUB_USER}", "password": "${DOCKERHUB_TOKEN}" }
    }
  },
  "autostart_policy": true,
  "replicas": 1,
  "networking": {
    "protocol": "http",
    "port": 8000,
    "auth": true,
    "load_balancer": "least_number_of_connections",
    "client_request_timeout": 100000,
    "server_response_timeout": 100000
  },
  "startup_probe": {
    "http": { "path": "/sdapi/v1/options", "port": 8000, "scheme": "http", "headers": [] },
    "initial_delay_seconds": 60,
    "period_seconds": 30,
    "timeout_seconds": 10,
    "failure_threshold": 20,
    "success_threshold": 1
  }
}
JSON
echo
echo "created — access domain appears in the portal / GET of the container group"
# gpu_classes (verified live 2026-08-28 against org repolex-ai):
#   ed563892-aacd-40f5-80b7-90c9be6c759b = RTX 4090 24GB (batch $0.16/hr)
#   a5db5c50-cbcb-4596-ae80-6a0c8090d80f = RTX 3090 24GB (batch $0.09/hr)
# Both clear the entrypoint's 20GB VRAM guard. Re-list with:
#   curl -sS -H "Salad-Api-Key: $SALAD_API_KEY" \
#     https://api.salad.com/api/public/organizations/$SALAD_ORG/gpu-classes
