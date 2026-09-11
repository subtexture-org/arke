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
#   GROUP_NAME=forge-3090 IMAGE=docker.io/goodlux/salad-forge:v2.2-<sha> \
#   GPU_CLASSES='["<id>","<id>"]' TS_TAG=tag:forge,tag:forge-3090 \
#   REPLICAS=5 PRIORITY=low ./deploy-salad.sh
#
# One group per SPEED CLASS (2026-09-03), each advertising its class tag so
# Arke's max_batch_by_tag caps it. Caps were MEASURED once the 125 s gateway wall
# was gone (2026-09-04, a real 3090 @1536×1536, 12 steps): b1 115 s, b2 180 s,
# b3 233 s, b4 278 s, b5 339 s, no memory cliff found. The old caps were about the
# wall, never the cards. Fleet strategy (2026-09-04): 3090s are cheap and
# plentiful, 4090s rarely fill — so:
#   forge-3090: 3090, 3090 Ti ONLY (the 5090 Laptop class is OUT — it died on
#               batches on 2026-09-02 and was never re-tested)   cap 5 (arke.yml max_batch_by_tag)
#   forge-5090: 5090                                              cap 6; stopped at 0 replicas since 2026-09-05
#   forge-3090-batch (2026-09-06): the same 3090/3090 Ti classes at Salad's "batch"
#               priority — the lowest tier, $0.09/$0.10 vs $0.143/$0.16 at low (~37%
#               cheaper). 3090s have never been short, so instances move here from
#               forge-3090 a few at a time. Created with REPLICAS=0 PRIORITY=batch;
#               mapped to tag:forge-3090 in arke.yml salad_groups (Arke reads that map
#               at start — restart Arke before the first instance moves, or the node
#               wears every class tag it advertises).
#   quota: 10 replicas across ALL groups, running or not — the render groups share it
#               with the perception group (iris/deploy/salad-percept, 2 replicas)
#   forge-4090: DELETED 2026-09-04 (held quota it never filled)
set -euo pipefail

: "${SALAD_API_KEY:?}"; : "${SALAD_ORG:?}"; : "${SALAD_PROJECT:?}"
: "${DOCKERHUB_USER:?}"; : "${DOCKERHUB_TOKEN:?}"
: "${TS_AUTHKEY:?}"; : "${FORGE_API_AUTH:?}"
: "${GROUP_NAME:?}"; : "${IMAGE:?}"; : "${GPU_CLASSES:?JSON list of gpu class ids}"
REPLICAS="${REPLICAS:-5}"; PRIORITY="${PRIORITY:-low}"; TS_TAG="${TS_TAG:-tag:forge}"
MEMORY_MB="${MEMORY_MB:-16384}"   # system RAM per machine; 16 GB swapped under this checkpoint, 24 GB is the 2026-09-11 test
# TS_DEBUG_MTU (2026-09-04, found live): the path from the Mac to a Salad node carries
# ~1208-byte packets and drops 1228+. Tailscale's default tun MTU is 1280, so every
# response bigger than one packet (GET /options, any render) vanished while
# /healthz and /sd-models sailed through. 1150 leaves margin; tailscaled reads it.
TS_DEBUG_MTU="${TS_DEBUG_MTU:-1150}"
# PATCHING A GROUP LATER: Salad's merge-patch REPLACES container.environment_variables
# wholesale — send ALL four keys every time, or the entrypoint dies on a missing
# FORGE_API_AUTH (2026-09-04: three groups lost their auth for one minute this way).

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
echo "created — no gateway; watch \`tailscale status\` for forge-* peers, and Arke /health .discovered"
# gpu_classes (verified live 2026-09-03 against org repolex-ai), low-priority $/hr:
#   851399fb-7329-4195-a042-d6514b28cf33 = RTX 5090 32GB       $0.31   49s per batch-3 (cap 6, test 8)
#   ed563892-aacd-40f5-80b7-90c9be6c759b = RTX 4090 24GB       $0.207  ~80s per batch-3 (cap 3)
#   a5db5c50-cbcb-4596-ae80-6a0c8090d80f = RTX 3090 24GB       $0.143  cap 5 (measured b5 339 s); $0.09 at batch priority
#   9998fe42-04a5-4807-b3a5-849943f16c38 = RTX 3090 Ti 24GB    $0.16   ~10% over 3090; cap 5; $0.10 at batch priority
#   83ef776e-ce34-4d89-8cf9-81898f1416fa = RTX 5090 Laptop 24GB $0.16  NOT USED — killed 12 of 14
#     batch-3 flights on 2026-09-02 under the old wall; untested since. Test alone before readmitting.
