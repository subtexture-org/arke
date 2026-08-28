# salad-forge build & deploy runbook

The container that turns a stranger's gaming PC into an Arke render backend.
Design notes and trial plan: M3RCUR14L `Soul/Exploration/salad-render-trial.md`.

## Why the build happens on a RunPod pod

The image is ~30GB (models baked in — Salad doesn't bill cold-boot time, and
baking keeps every token off the nodes). Building on a datacenter pod means the
~20GB of model downloads and the ~30GB registry push ride datacenter bandwidth,
not a home uplink. RunPod pods have no docker daemon, and their runtime blocks **every** namespace
syscall and **mknod** — so buildah/podman are dead on arrival and a chroot jail
can't be furnished with /dev. The working recipe (proven 2026-08-28, five
failed attempts first) is **bare kaniko**, with three hard rules:

1. **Base image == the pod's own image** (see the Dockerfile FROM comment).
   Bare kaniko unpacks the base over the live host without cleaning it; a
   foreign base breeds a distro chimera that fails one library at a time.
   With base==host the extraction is an identity operation — and sshd even
   survives, so the pod stays reachable between attempts.
2. **Sweep between reruns**: `rm -rf /app /entrypoint.sh` — a failed run's
   build artifacts poison the next one (git clone refuses, etc.).
3. **OOM-safe snapshot flags**: `--snapshot-mode=redo --compressed-caching=false`
   and NO `--single-snapshot` — the single 30GB snapshot blows through the
   pod's 31GB cgroup memory cap (the kernel kills kaniko silently at the
   very last step).

Log everything to `/proc/1/fd/1` (tee) so `runpodctl pod logs` works as the
watch channel even if sshd dies — silent failure on a blind pod cost 100
minutes once. Gate any log-grep on a per-run marker; old runs' FAILED lines
persist in the container log.

## Build steps (pod-side)

1. Create a throwaway CPU pod, ~150GB container disk, any region.
2. `scp` this directory to the pod.
3. On the pod: `CIVITAI_TOKEN=<token> ./fetch-models.sh`
   (token passed inline for the one checkpoint download — never stored).
4. Build + push in one step (creds via env for the single invocation):
   ```
   DOCKERHUB_USER=<user> DOCKERHUB_TOKEN=<token> \
   IMAGE_TAG=<user>/<repo>:v2-f27709a4 ./build-pod.sh
   ```
5. Terminate the pod. Nothing persists except the pushed image.

## Deploy (Salad portal or API)

- Container group: image `docker.io/<user>/<repo>:v2-f27709a4` (private —
  provide the pull credential once; Salad copies the image into its own
  registry and the credential is discarded).
- Resources: 24GB-class GPU (RTX 4090 tier), lowest/low priority first,
  8 vCPU / 16GB RAM, 1 replica.
- Container Gateway: enable, port **8000** (the socat IPv6 shim), auth ON
  (requests then need the `Salad-Api-Key` header).
- Startup probe: HTTP GET `/sdapi/v1/options` on port 8000, generous initial
  delay (model load takes ~2 min after the ~15 min first image pull).
- Env: optionally `MIN_VRAM_MIB` (default 20000) — the entrypoint refuses
  nodes with less and exits so Salad reallocates.

## Wire into Arke

- `~/.config/arke/arke.yml`: add `salad-1: https://<access-domain>` under
  `render_servers`, and the `Salad-Api-Key` header for that server (needs the
  per-server-headers change in relay.py — see repo issue/notes).
- Keep `render_pool.enabled` WITHOUT salad-1 until the node has proven itself
  with manual test renders; then add it and let Horae discover the capacity.

## Trial measurements (the point of all this)

Count over a real day, then a week: node reallocations, renders lost to churn
(should equal requeues, not failures), effective cost per render vs the
$0.0050 RunPod baseline, and time-to-serving after each reallocation.
