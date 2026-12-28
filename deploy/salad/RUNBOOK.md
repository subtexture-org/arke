# salad-forge build and deploy runbook

The container that turns a rented consumer GPU on SaladCloud into an Arke render
server. Nothing here names an account: the registry account, image name, Salad
organization and Salad project are all given as environment variables, and the
scripts stop if one is missing.

| variable | what it is |
|---|---|
| `DOCKERHUB_USER`, `DOCKERHUB_TOKEN` | registry account and token, for the push and for Salad's pull |
| `IMAGE_TAG` | `<registry account>/<image name>:<tag>` to build and push |
| `BASE_IMAGE` | the image a layered Dockerfile builds on (`docker.io/<account>/<image>:<tag>`) |
| `IMAGE` | the full image reference a container group runs |
| `SALAD_API_KEY`, `SALAD_ORG`, `SALAD_PROJECT` | Salad credentials and where the group is created |
| `GROUP_NAME`, `GPU_CLASSES`, `TS_TAG` | the group's name, its GPU class ids, and the tailnet tags its nodes carry |
| `TS_AUTHKEY`, `FORGE_API_AUTH` | the tailnet auth key and the `user:password` Forge requires |

## Why the build happens on a RunPod pod

The image is about 30 GB (models baked in: Salad does not bill cold-boot time, and
baking keeps every token off the nodes). Building on a datacenter pod puts the
model downloads and the registry push on datacenter bandwidth. RunPod pods have no
docker daemon, and their runtime blocks every namespace syscall and mknod, so
buildah and podman do not work and a chroot cannot be given a /dev. What works is
bare kaniko, with three rules:

1. **Base image == the pod's own image** (see the Dockerfile FROM comment).
   Bare kaniko unpacks the base over the live host without cleaning it; a
   different base leaves a mix of two distributions that fails one library at a
   time. With the same base the extraction changes nothing, and sshd survives.
2. **Sweep between reruns**: `rm -rf /app /entrypoint.sh`. A failed run's build
   files break the next one.
3. **Memory-safe snapshot flags**: `--snapshot-mode=redo --compressed-caching=false`
   and no `--single-snapshot`. A single 30 GB snapshot exceeds the pod's memory
   limit and the kernel kills kaniko at the last step without a message.

Log everything to `/proc/1/fd/1` (tee) so `runpodctl pod logs` shows progress even
if sshd dies. Gate any log search on a per-run marker: old runs' FAILED lines stay
in the container log.

## Building the base image (models baked in)

Needed only to rebuild the base from scratch.

1. Create a throwaway pod with about 150 GB of container disk, any region.
2. `scp` this directory to the pod.
3. On the pod: `CIVITAI_TOKEN=<token> ./fetch-models.sh`
   (the token is passed for the one checkpoint download and never stored).
4. Build and push in one step:
   ```
   DOCKERHUB_USER=<account> DOCKERHUB_TOKEN=<token> \
   IMAGE_TAG=<account>/<image>:<tag> DF=Dockerfile ./build-pod-kaniko.sh
   ```
5. Terminate the pod. Nothing persists except the pushed image.

## What the node image does

| part | behaviour |
|---|---|
| nginx on :8000 | passes seven sdapi paths (`nginx.conf.template`) and answers 404 for the rest; `/options` is GET-only |
| Forge | `--server-name 127.0.0.1` (loopback only) with `--api-auth user:pass`; Arke sends Basic on every call |
| network | no Salad Container Gateway and no public hostname: the node joins the tailnet (`tailscaled --tun=userspace-networking`) and Arke reaches it at its tailnet address |
| name | each node is its own name (`forge-<SALAD_MACHINE_ID>`); Arke finds it by tag (`arke.discovery`) |
| output | `config.json` sets `samples_save` and `grid_save` false, so no render is kept on the node's disk; the API response carries the bytes |

Without the proxy, anyone who could reach the node would have the whole web UI,
`/docs`, `/config`, `/internal/sysinfo`, every script and a writable
`/sdapi/v1/options`.

## One-time setup (Tailscale admin console)

1. **Tag owner.** In the ACL policy: `"tagOwners": {"tag:forge": ["autogroup:admin"]}`.
2. **ACL.** Forge nodes must accept from the machine running Arke and reach nothing:
   ```
   "acls": [
     {"action": "accept", "src": ["autogroup:member"], "dst": ["tag:forge:8000"]},
     ...your existing rules...
   ]
   ```
   Nothing grants `src: tag:forge`, so a node cannot reach that machine or another node.
3. **Auth key.** Settings → Keys → Generate: **Reusable**, **Ephemeral** (a node
   that goes offline is removed automatically), **Pre-authorized**,
   **Tags: tag:forge**, expiry 90 days. This is `TS_AUTHKEY`.
4. **Forge credential.** `FORGE_API_AUTH=forge:$(openssl rand -hex 16)`. It goes on
   the Salad group as an environment variable and into a secret file that Arke's
   config names with `render_discovery.tailscale.api_auth_file` (plain
   `user:pass`; Arke builds the header).
5. **The machine running Arke.** `tailscale up`. Arke runs the `tailscale` command;
   set `tailscale_bin` in Arke's config if it is not on PATH.

## Building a layered image

`Dockerfile.layered` adds nginx, gettext-base, tailscale, the allowlist, the
entrypoint and config.json to an image that already holds the models. There is no
model download, and the push is one layer (base layers go by reference).

Build it on a pod: a local build needs the full base image on local disk.

1. RunPod pod, image `runpod/pytorch:1.0.2-cu1281-torch280-ubuntu2404` (the base
   the whole chain sits on; rule 1 still holds), 150 GB container disk, any cheap
   GPU (CPU pods limit the container disk to 30 GB).
2. `scp Dockerfile.layered nginx.conf.template entrypoint.sh config.json` to
   `/workspace/ctx/`, and `build-pod-kaniko.sh` to `/workspace/`.
3. ```
   DOCKERHUB_USER=<account> DOCKERHUB_TOKEN=<token> \
   IMAGE_TAG=<account>/<image>:<tag> BASE_IMAGE=docker.io/<account>/<image>:<base tag> \
   nohup /workspace/build-pod-kaniko.sh > /workspace/kaniko.log 2>&1 &
   ```
   The script fetches crane and the kaniko executor, writes a one-shot docker
   config, builds with the memory-safe flags, pushes, and deletes the credential.
4. Terminate the pod.

## The vanilla image (stock Krea 2 Turbo)

`make_vanilla_layer.py` writes one layer tar holding the stock
`krea2_turbo_fp8_scaled.safetensors`, a `config.json` that makes it the default
checkpoint for the krea preset, the Punctum Steer extension, and a whiteout that
removes the finetune checkpoint from the image's filesystem. `crane append` puts that
layer on an existing layered image; the base layers go by reference, so only the
new layer (about 13 GB) is uploaded.

Run it where the upload is fast (a Colab CPU runtime works; no GPU is needed):

1. Download the checkpoint from Hugging Face (`Comfy-Org/Krea-2`,
   `diffusion_models/krea2_turbo_fp8_scaled.safetensors`) and check its SHA-256
   (`eb4dd8c612cfd10f64f25b057e6e6bbcb5737c94a7372177e456dbf7579502f1`).
2. Fetch `extensions/punctum-steer/scripts/punctum_steer.py` from the punctum repo at
   `PUNCTUM_REF`.
3. `python3 make_vanilla_layer.py <checkpoint> punctum_steer.py layer.tar`
4. `DOCKER_CONFIG=<dir with a one-shot config.json> crane append -b
   docker.io/<account>/<image>:<base tag> -f layer.tar -t docker.io/<account>/<image>:<tag>`

The finetune's bytes stay in the image's download (a whiteout hides a file, it does
not shrink the layer below it), so the pull is the base size plus 13 GB.

### A new Punctum Steer only

To move the vanilla image to a newer Punctum Steer, append one more small layer that
holds just `app/forge-neo/extensions/punctum-steer/scripts/punctum_steer.py` (a few
KB) to the current vanilla tag, with the same `crane append` and a new tag. Nothing
else is rebuilt or uploaded, and a node that already holds the old tag pulls only that
layer. Check it by reading the top layer (`crane manifest`, then `crane blob` on the
last layer's digest), not with `crane export`, which streams the whole image.

## The Dockerfiles

| file | builds on | what it adds |
|---|---|---|
| `Dockerfile` | the pod's base image | Forge, the baked models, and the Punctum Steer extension at a pinned commit (`PUNCTUM_REF`) |
| `Dockerfile.layered` | an image with the models (`BASE_IMAGE`) | SageAttention 2.2.0 built for compute capability 8.6 / 8.9 / 12.0; the entrypoint, which runs Forge with `--sage --cuda-malloc` and copies its console to `/var/log/forge.log`, served read-only at `:8000/forge.log` behind the API credential |
| `Dockerfile.int8` | a layered image (`BASE_IMAGE`) | an INT8 checkpoint set as the default model, for the 3090 class |
| `Dockerfile.int8cr` | a layered image (`BASE_IMAGE`) | an INT8 ConvRot checkpoint set as the default model, for the 3090 class |

`Dockerfile.layered` installs the same Punctum Steer extension, so an image layered on
an older base has it too. To move to a newer version, change `PUNCTUM_REF` in both files
and rebuild.

One group per class tag (`deploy-salad.sh` header). `MEMORY_MB` matters: a host
with too little system memory swaps under a large checkpoint and renders at a
fraction of its speed.

## Adding a group to a running Arke

1. Arke's config: add the `render_discovery.tailscale` table (see
   `config.example.toml`) and restart Arke. `/arke/health` gains a `discovered`
   block, empty until nodes appear.
2. Run `./deploy-salad.sh` with the variables above.
3. Watch `tailscale status` for `forge-*` peers, then `discovered` in Arke's
   health: a node turns `ready: true` when its `/healthz` answers (Forge loaded,
   about two minutes after the image pull). Arke dispatches to it from then on.
4. Warm each node once (`POST /sdapi/v1/txt2img`, batch 1, with the Basic header,
   straight at `http://<tailnet-ip>:8000`): the first render on a cold node is slow.

## What stays true

The pixels still render on someone else's GPU, and the tailnet link does not change
that. Use a class's `max_batch` limit that the class has been measured to hold; add
a slower class with its own tag, `max_batch_by_tag` entry and auth key.

## Known traps

- **MTU.** The path to a Salad node can drop packets well under Tailscale's 1280
  default MTU. Small responses then work (`/healthz`, `/sd-models`) while every
  multi-packet response hangs (`/options`, renders). `TS_DEBUG_MTU=1150` on the
  group fixes it; `deploy-salad.sh` sets it. Test: `ping -s 1200 <node-ip>`.
- **Merge-patch replaces `environment_variables`.** Send all keys every time.
- **A recreated container is a new tailnet node with the same hostname.** The old
  entry lingers offline; `arke.discovery` prefers the online one.
- **Groups are created `pending` for about ten minutes and do not autostart.**
  `POST /start` after they reach `stopped`.
- **Salad limits replicas per organization across all groups, running or not.**
- **Container logs are in the Salad portal only.** There is no API for them.
