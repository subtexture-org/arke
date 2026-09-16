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


---

# v2.2 — locked down, on the tailnet (2026-09-02; deployed 2026-09-03)

## Why

Audit of a live v2.1 node WITH the gateway key (2026-09-02): the whole Gradio UI
(`/`), `/docs`, `/config`, `/internal/sysinfo` (platform + paths), every script,
and a **writable** `/sdapi/v1/options` — anyone holding the org key could change
the checkpoint or output dirs. `/file=` was path-restricted (403); that was the
only lock. `socat` forwarded everything. And the org key is the billing key.

## What v2.2 changes on the node

| v2.1 | v2.2 |
|---|---|
| socat :8000 → forge, everything | nginx :8000, **seven paths** (`nginx.conf.template`), 404 the rest; `/options` GET-only |
| forge `--listen` (all interfaces) | forge `--server-name 127.0.0.1`, loopback only |
| no API credential | forge `--api-auth user:pass`; Arke sends Basic on every call |
| Salad Container Gateway, public hostname, org key | **no gateway**; node joins the tailnet (`tailscaled --tun=userspace-networking`), Arke addresses it by tailnet IP over WireGuard |
| 5 names → 1 gateway, capacity probe against api.salad.com | each node is its own name (`forge-<SALAD_MACHINE_ID>`); Arke discovers by tag (`arke.discovery`) |
| 125 s gateway wall | none — it was the gateway's timeout |

## One-time setup (Tailscale admin console)

1. **Tag owner.** In the ACL policy: `"tagOwners": {"tag:forge": ["autogroup:admin"]}`.
2. **ACL.** Forge nodes must accept from the Mac and reach nothing:
   ```
   "acls": [
     {"action": "accept", "src": ["autogroup:member"], "dst": ["tag:forge:8000"]},
     ...your existing rules...
   ]
   ```
   Nothing grants `src: tag:forge`, so a node cannot reach the Mac or each other.
3. **Auth key.** Settings → Keys → Generate: **Reusable**, **Ephemeral** (a node
   that goes offline is removed automatically — Salad churn cleans itself up),
   **Pre-authorized**, **Tags: tag:forge**, expiry 90 days. This is `TS_AUTHKEY`.
4. **Forge credential.** `FORGE_API_AUTH=forge:$(openssl rand -hex 16)`. Goes on the
   Salad group as an env var AND in `~/.config/arke/arke.yml` under
   `render_discovery.tailscale.api_auth` (plain `user:pass`; Arke builds the header).
5. **The Mac.** `tailscale up` (the CLI is installed at `/opt/homebrew/bin/tailscale`,
   the daemon was not running on 2026-09-02). Arke shells out to it.

## Build

v2.2 is LAYERED on the pushed v2.1 image (`Dockerfile.layered`): only nginx,
gettext-base, tailscale, the allowlist, the entrypoint and config.json are new.
No model download, no 26 GB re-bake, and the push is one layer (base layers go
by reference). Tag `v2.2-f27709a4`.

Do it on a pod, not the Mac (2026-09-03: a local `docker build` filled the Mac's
disk — Docker.raw grew to 104 GB — and the retry pulled at 2.8 MB/s):

1. RunPod pod, image `runpod/pytorch:1.0.2-cu1281-torch280-ubuntu2404` (the base
   the whole chain sits on — rule 1 still holds), 150 GB container disk, any cheap
   GPU (CPU pods cap the container disk at 30 GB). ~$0.27/h.
2. `scp Dockerfile.layered nginx.conf.template entrypoint.sh config.json` →
   `/workspace/ctx/`, and `build-pod-kaniko.sh` → `/workspace/`.
3. `DOCKERHUB_USER=<u> DOCKERHUB_TOKEN=<t> IMAGE_TAG=<u>/salad-forge:v2.2-f27709a4
   nohup /workspace/build-pod-kaniko.sh > /workspace/kaniko.log 2>&1 &`
   The script fetches crane + the kaniko executor, writes a one-shot docker
   config, builds with the OOM-safe flags, pushes, and deletes the credential.
4. Terminate the pod.

`build-pod.sh` (buildah) is kept as history only — buildah cannot run on RunPod.

## Image lineage after v2.2

| tag | on top of | what changed |
|---|---|---|
| `v2.3-f27709a4` | v2.2 | `Dockerfile.layered`: SageAttention 2.2.0 built for 8.6 / 8.9 / 12.0; entrypoint runs forge with `--sage --cuda-malloc` (v2.2 ran PyTorch attention on every card) |
| `v2.5-f27709a4` | v2.3 | forge's console teed to `/var/log/forge.log`, served read-only at `:8000/forge.log` behind the API credential — the s/it readout is the speed metric |
| `v2.4-int8` | v2.3 | `Dockerfile.int8`: an INT8 comfy_quant checkpoint pinned (3090 class test) |
| `v2.6-int8cr` | v2.5 | `Dockerfile.int8cr`: KREA 2 Turbo INT8 ConvRot checkpoint pinned (3090 class test) |

One group per class tag (`deploy-salad.sh` header); `MEMORY_MB` matters — a 16 GB host
swaps under this checkpoint on a 3090 and renders at a third of its speed.

## Cutover (when the fleet is quiet)

1. `arke.yml`: add the `render_discovery.tailscale` block (see `arke.default.yml`).
   Leave the existing `s3-*`/probe entries in place — both groups serve during the switch.
2. Restart Arke; `/health` gains a `discovered` block (empty until nodes appear).
3. `./deploy-salad.sh` with the env above → `GROUP_NAME=salad-forge-6`.
4. Watch `tailscale status` for `forge-*` peers, then Arke `/health .discovered`:
   a node flips `ready: true` when its `/healthz` answers (forge loaded, ~2 min
   after the image pull). Arke starts dispatching to it on the next flight.
5. Warm each node once (`POST /sdapi/v1/txt2img`, batch 1, with the Basic header,
   straight at `http://<tailnet-ip>:8000`) — the cold first render still costs ~16 s.
6. Delete the old gateway group; remove `s3-*` and `render_capacity_probes` from
   `arke.yml`; restart Arke. Rotate the Salad org key (it has been in `arke.yml`
   and on the wire since August); it is no longer needed on the render path.

## What stays true

v2.2's `config.json` also sets `samples_save`/`grid_save` **false**: v2.1 nodes kept a copy of every
render under `output/txt2img-images/` on the node's own disk for the container's lifetime
(found 2026-09-03). The API response carries the bytes; the disk copy was pure exposure.


The pixels still render on a stranger's GPU. TLS-to-the-node does not change that;
only clxbox is inside the walls. `max_batch` stays 3 for this class list — add the
laptop class only with `max_batch_by_tag: {"tag:forge-laptop": 2}` and a second
auth key carrying that tag.

## Known traps (2026-09-04, all found live)

- **MTU.** Mac → Salad node passes ~1208-byte packets, drops 1228+. Tailscale's
  1280 default meant every multi-packet response hung forever while small ones
  worked (`/healthz` 200, `/sd-models` 200, `/options` never, renders never;
  forge then wedges and answers "repeat dims" errors). `TS_DEBUG_MTU=1150` on the
  group fixes it; `deploy-salad.sh` sets it. Test: `ping -s 1200 <node-ip>`.
- **Merge-patch replaces `environment_variables`.** Send all keys every time.
- **Recreated container = new tailnet node, same hostname.** The old entry lingers
  offline; `arke.discovery` prefers the online one (6d1ce94). Before that fix Arke
  rendered into a ghost for twenty minutes.
- **Groups create in `pending` for ~10 min and do not autostart.** `POST /start`
  after they reach `stopped`.
- **Org replica quota is 10 across all groups, running or not.** Ask Salad for more.
- **Container logs are portal-only.** No API. When a node misbehaves, the person
  with the portal open is the fastest instrument.
