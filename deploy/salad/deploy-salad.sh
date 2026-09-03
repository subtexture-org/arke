#!/usr/bin/env bash
# Creates a salad-forge v2.2 container group via SaladCloud's public API.
#
# v2.2 (2026-09-02): NO Container Gateway. The node joins the tailnet on boot and
# Arke finds it there (arke.discovery). Nothing about this group is reachable from
# the public internet. Salad's startup probe hits the node's own /healthz, which
# answers 200 only once forge itself is up.
#
# Usage (every credential via env, for this one invocation):
#   SALAD_API_KEY=<key> SALAD_ORG=repolex-ai SALAD_PROJECT=m3rc-magic \
#   DOCKERHUB_USER=<user> DOCKERHUB_TOKEN=<token> \
#   TS_AUTHKEY=<tag-scoped ephemeral reusable key> FORGE_API_AUTH=forge:<secret> \
#   GROUP_NAME=salad-forge-6 IMAGE=docker.io/goodlux/salad-forge:v2.2-<sha> \
#   REPLICAS=5 PRIORITY=low ./deploy-salad.sh
set -euo pipefail

: "${SALAD_API_KEY:?}"; : "${SALAD_ORG:?}"; : "${SALAD_PROJECT:?}"
: "${DOCKERHUB_USER:?}"; : "${DOCKERHUB_TOKEN:?}"
: "${TS_AUTHKEY:?}"; : "${FORGE_API_AUTH:?}"
: "${GROUP_NAME:?}"; : "${IMAGE:?}"
REPLICAS="${REPLICAS:-5}"; PRIORITY="${PRIORITY:-low}"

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
      "memory": 16384,
      "shm_size": 64,
      "gpu_classes": [
        "851399fb-7329-4195-a042-d6514b28cf33",
        "ed563892-aacd-40f5-80b7-90c9be6c759b"
      ]
    },
    "priority": "${PRIORITY}",
    "environment_variables": {
      "TS_AUTHKEY": "${TS_AUTHKEY}",
      "FORGE_API_AUTH": "${FORGE_API_AUTH}"
    },
    "registry_authentication": {
      "basic": { "username": "${DOCKERHUB_USER}", "password": "${DOCKERHUB_TOKEN}" }
    }
  },
  "autostart_policy": true,
  "restart_policy": "always",
  "replicas": ${REPLICAS},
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
echo "created — no gateway; watch \`tailscale status\` for forge-* peers, and Arke /health .discovered"
# gpu_classes (verified live 2026-09-02 against org repolex-ai):
#   851399fb-7329-4195-a042-d6514b28cf33 = RTX 5090 32GB  (low $0.31/hr) — 49s per batch-3
#   ed563892-aacd-40f5-80b7-90c9be6c759b = RTX 4090 24GB  (low $0.207/hr) — ~80s per batch-3
#   83ef776e-ce34-4d89-8cf9-81898f1416fa = RTX 5090 LAPTOP 24GB — NOT listed: ~2x slower,
#     killed 12 of 14 batch-3 flights on 2026-09-02. Add it only with max_batch_by_tag ≤ 2.
