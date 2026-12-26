#!/usr/bin/env bash
# Colab forge node: Forge (forge-neo) with stock Krea 2 Turbo on a Colab GPU, joined to
# the tailnet as a render server that Arke finds the same way it finds the Salad forge
# nodes (tailnet tag tag:forge, the allowlisting nginx front on port 8000).
#
# Colab runs no custom image, so this script does on the VM what the Salad forge image
# does at build time and boot. It is safe to run again: every step checks what is
# already there.
#
# Run on the VM as root, from the folder holding this script, fetch_models.py and
# nginx.conf.template, with TS_AUTHKEY and FORGE_API_AUTH in the environment.
#
# Environment:
#   TS_AUTHKEY      tailnet key or OAuth client secret that may tag tag:forge; without it
#                   the node does not join the tailnet (useful only to test the install)
#   FORGE_API_AUTH  user:pass, the sdapi credential Arke sends to discovered nodes (required)
#   NODE_NAME       tailnet hostname (default forge-colab-<gpu>, or forge-colab-<gpu>-<NODE_SUFFIX>)
#   NODE_SUFFIX     added to the default hostname, so two nodes on the same card type differ
#   TS_TAG          tags to advertise (default tag:forge)
#   ROOT            install folder (default /content/forgenode)
#
# Log lines a person needs start with "stage:" or "STOP:". Forge logs to $ROOT/forge.log.
set -euo pipefail
trap 'echo "STOP: setup failed at line $LINENO"' ERR
HERE="$(cd "$(dirname "$0")" && pwd)"
# Colab's kernel environment sends uv installs to the system Python and puts its own
# modules on PYTHONPATH; neither belongs in this node's venv.
unset UV_SYSTEM_PYTHON PYTHONPATH
ROOT="${ROOT:-/content/forgenode}"
FORGE_REPO=https://github.com/Haoming02/sd-webui-forge-classic.git
FORGE_COMMIT=f27709a4bf756078b89c947bd256d1c19ada71ef
PUNCTUM_REF=5b5f406720b9bd5517b7e9acac1c272c81e57986
PYTHON_VERSION=3.13
TORCH_VERSION=2.11.0
TORCH_INDEX=https://download.pytorch.org/whl/cu130
SAGE_VERSION=1.0.6
TAILSCALE_VERSION=1.102.3
TS_TAG="${TS_TAG:-tag:forge}"
T0=$(date +%s)
mins() { echo $(( ( $(date +%s) - T0 + 30 ) / 60 )); }
stop() { echo "STOP: $1"; exit 1; }

: "${FORGE_API_AUTH:?STOP: FORGE_API_AUTH is required (Forge refuses calls without it)}"
mkdir -p "$ROOT"

# ── 1. Hardware ───────────────────────────────────────────────────────────────
gpu=$(nvidia-smi --query-gpu=name --format=csv,noheader | head -1)
vram=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits | head -1 | tr -d ' ')
driver=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader | head -1 | tr -d ' ')
mem=$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo)
disk=$(df -BG --output=avail "$ROOT" | tail -1 | tr -dc 0-9)
echo "stage: hardware: ${gpu}, ${vram} MiB GPU, driver ${driver}, ${mem} MB memory, ${disk} GB disk free"
[ "${driver%%.*}" -ge 580 ] || stop "driver ${driver} is older than 580, which torch cu130 needs"
[ "$disk" -ge 40 ] || stop "only ${disk} GB disk free; the models and venv need about 40"

# ── 2. Forge at the commit the other forge servers run, in its own venv ──────
# Every uv call names the venv's interpreter, and the venv only counts as installed
# once torch imports from it and sees the GPU.
if ! "$ROOT/venv/bin/python" -c "import torch, sageattention" 2>/dev/null; then
    command -v uv >/dev/null || pip install -q uv
    [ -d "$ROOT/forge-neo/.git" ] || git clone -q "$FORGE_REPO" "$ROOT/forge-neo"
    # The commit is no longer on any branch upstream, so it is fetched by its full id.
    git -C "$ROOT/forge-neo" cat-file -e "$FORGE_COMMIT^{commit}" 2>/dev/null \
        || git -C "$ROOT/forge-neo" fetch -q origin "$FORGE_COMMIT"
    git -C "$ROOT/forge-neo" checkout -q "$FORGE_COMMIT"
    rm -rf "$ROOT/venv" "$ROOT/venv.tmp"
    env -u UV_SYSTEM_PYTHON -u UV_PYTHON uv venv -q -p "$PYTHON_VERSION" "$ROOT/venv.tmp"
    VPY="$ROOT/venv.tmp/bin/python"
    uvp() { env -u UV_SYSTEM_PYTHON uv pip install -q --python "$VPY" "$@"; }
    uvp "torch==${TORCH_VERSION}" torchvision --index-url "$TORCH_INDEX"
    uvp -r "$ROOT/forge-neo/requirements.txt"
    uvp "sageattention==${SAGE_VERSION}" triton
    mv "$ROOT/venv.tmp" "$ROOT/venv"
fi
"$ROOT/venv/bin/python" -c "import torch; assert torch.cuda.is_available(); print('stage: torch', torch.__version__, 'cuda', torch.version.cuda)" \
    || stop "torch does not import or sees no GPU in $ROOT/venv"
echo "stage: Forge installed after $(mins) min"

# The Punctum Steer extension at the commit the other forge servers pin, so a render
# that names it in alwayson_scripts works here as it does on clxbox.
EXT="$ROOT/forge-neo/extensions/punctum-steer"
if [ ! -d "$EXT/scripts" ]; then
    rm -rf /tmp/punctum
    git clone -q https://github.com/subtexture-org/punctum.git /tmp/punctum
    git -C /tmp/punctum checkout -q "$PUNCTUM_REF"
    mkdir -p "$EXT" && cp -r /tmp/punctum/extensions/punctum-steer/scripts "$EXT/"
    rm -rf /tmp/punctum "$EXT/scripts/__pycache__"
fi

# ── 3. Models: stock Krea 2 Turbo and the two modules it needs ───────────────
M="$ROOT/forge-neo/models"
mkdir -p "$M/Stable-diffusion" "$M/VAE" "$M/text_encoder"
KREA=https://huggingface.co/Comfy-Org/Krea-2/resolve/main
QWEN=https://huggingface.co/Comfy-Org/Qwen-Image_ComfyUI/resolve/main
cat > "$ROOT/models.manifest" <<EOF
Stable-diffusion/krea2_turbo_fp8_scaled.safetensors|$KREA/diffusion_models/krea2_turbo_fp8_scaled.safetensors|13141730784
VAE/qwen_image_vae.safetensors|$QWEN/split_files/vae/qwen_image_vae.safetensors|253806246
text_encoder/qwen3vl_4b_fp8_scaled.safetensors|$KREA/text_encoders/qwen3vl_4b_fp8_scaled.safetensors|5242467968
EOF
echo "stage: fetching models after $(mins) min"
MODELS_DIR="$M" RANGES=16 FETCH_DEADLINE_MIN=30 "$ROOT/venv/bin/python" "$HERE/fetch_models.py" "$ROOT/models.manifest" \
    || stop "model download failed"
# The same check the Salad image runs on its baked files.
( cd "$M" && sha256sum -c - <<EOF
eb4dd8c612cfd10f64f25b057e6e6bbcb5737c94a7372177e456dbf7579502f1  Stable-diffusion/krea2_turbo_fp8_scaled.safetensors
a70580f0213e67967ee9c95f05bb400e8fb08307e017a924bf3441223e023d1f  VAE/qwen_image_vae.safetensors
54bd5144df0bbc25dd6ccadfcb826b521445a1b06ae5a42570bdd2974ca87094  text_encoder/qwen3vl_4b_fp8_scaled.safetensors
EOF
) >/dev/null || stop "a model file does not match its known SHA-256"
echo "stage: models ready after $(mins) min"

# Forge's settings: the krea preset on the stock checkpoint, nothing saved to disk.
"$ROOT/venv/bin/python" - "$ROOT/forge-neo/config.json" "$M" <<'EOF'
import json, os, sys
path, m = sys.argv[1], sys.argv[2]
c = json.load(open(path)) if os.path.exists(path) else {}
mods = [f"{m}/VAE/qwen_image_vae.safetensors", f"{m}/text_encoder/qwen3vl_4b_fp8_scaled.safetensors"]
c.update({
    # Without the current version id Forge stops at boot and waits for Enter.
    "VERSION_UID": "PY313",
    "sd_model_checkpoint": "krea2_turbo_fp8_scaled.safetensors",
    "forge_preset": "krea",
    "forge_checkpoint_krea": "krea2_turbo_fp8_scaled.safetensors",
    "forge_additional_modules": mods,
    "forge_additional_modules_krea": mods,
    "CLIP_stop_at_last_layers": 2,
    "enable_pnginfo": True,
    "samples_save": False,
    "grid_save": False,
    "save_images_before_highres_fix": False,
    "save_incomplete_images": False,
})
json.dump(c, open(path, "w"), indent=4)
EOF

# ── 4. Tailnet: a kernel TUN device when the VM allows one, else userspace ────
if [ -z "${TS_AUTHKEY:-}" ]; then
    echo "stage: no TS_AUTHKEY, so not joining the tailnet; Arke cannot reach this node"
else
if ! command -v tailscaled >/dev/null; then
    curl -fsSL "https://pkgs.tailscale.com/stable/tailscale_${TAILSCALE_VERSION}_amd64.tgz" | tar -xz -C /tmp
    install -m 0755 /tmp/tailscale_${TAILSCALE_VERSION}_amd64/tailscale /tmp/tailscale_${TAILSCALE_VERSION}_amd64/tailscaled /usr/local/bin/
fi
TS="tailscale --socket=/run/tailscale/tailscaled.sock"
TUN_MODE=userspace
if ! $TS status >/dev/null 2>&1; then
    mkdir -p /var/lib/tailscale /run/tailscale /dev/net
    [ -c /dev/net/tun ] || mknod /dev/net/tun c 10 200 2>/dev/null || true
    if [ "${TS_TUN:-kernel}" = kernel ] && [ -c /dev/net/tun ]; then
        setsid nohup tailscaled --tun=tailscale0 --state=/var/lib/tailscale/tailscaled.state \
              --socket=/run/tailscale/tailscaled.sock >"$ROOT/tailscaled.log" 2>&1 &
        for i in $(seq 1 15); do $TS status >/dev/null 2>&1 && break; sleep 1; done
        if ip link show tailscale0 >/dev/null 2>&1; then
            TUN_MODE=kernel
        else
            pkill -x tailscaled || true; sleep 2
        fi
    fi
    if [ "$TUN_MODE" = userspace ]; then
        # 1150: the same packet size the Salad nodes need.
        TS_DEBUG_MTU="${TS_DEBUG_MTU:-1150}" setsid nohup tailscaled --tun=userspace-networking \
              --state=/var/lib/tailscale/tailscaled.state \
              --socket=/run/tailscale/tailscaled.sock >"$ROOT/tailscaled.log" 2>&1 &
        for i in $(seq 1 30); do $TS status >/dev/null 2>&1 && break; sleep 1; done
    fi
else
    ip link show tailscale0 >/dev/null 2>&1 && TUN_MODE=kernel
fi
echo "stage: tailnet device: ${TUN_MODE}"
slug=$(echo "$gpu" | tr 'A-Z' 'a-z' | sed 's/nvidia//' | tr -c 'a-z0-9' '-' | tr -s '-' | cut -c1-30 | sed 's/^-*//;s/-*$//')
NODE_NAME="${NODE_NAME:-forge-colab-${slug}${NODE_SUFFIX:+-$NODE_SUFFIX}}"
# An OAuth client secret joins as an ephemeral, preauthorized node: it leaves the
# tailnet by itself once the VM is gone.
KEY="$TS_AUTHKEY"
case "$KEY" in tskey-client-*) [[ "$KEY" == *\?* ]] || KEY="${KEY}?ephemeral=true&preauthorized=true";; esac
$TS up --authkey="$KEY" --hostname="$NODE_NAME" --advertise-tags="$TS_TAG" \
       --accept-dns=false --accept-routes=false >/dev/null \
    || stop "could not join the tailnet; see $ROOT/tailscaled.log"
unset KEY
echo "stage: tailnet joined as ${NODE_NAME} ($($TS ip -4)) after $(mins) min"
fi

# ── 5. nginx on :8000, the only listener the tailnet reaches ─────────────────
# envsubst comes from gettext-base, which Colab's image does not carry.
{ command -v nginx && command -v envsubst; } >/dev/null || { apt-get -qq update \
    && DEBIAN_FRONTEND=noninteractive apt-get -qq install -y nginx gettext-base >/dev/null; }
export FORGE_API_AUTH_B64
FORGE_API_AUTH_B64="$(printf '%s' "$FORGE_API_AUTH" | base64 -w0)"
envsubst '${FORGE_API_AUTH_B64}' < "$HERE/nginx.conf.template" | sed "s#/var/log/forge.log#$ROOT/forge.log#" > "$ROOT/nginx.conf"
unset FORGE_API_AUTH_B64
printf '%s:%s\n' "${FORGE_API_AUTH%%:*}" "$(openssl passwd -apr1 "${FORGE_API_AUTH#*:}")" > /etc/nginx/.htpasswd
chmod 644 /etc/nginx/.htpasswd
touch "$ROOT/forge.log"
nginx -t -c "$ROOT/nginx.conf" >/dev/null 2>&1 || stop "nginx config does not load"
[ -f /tmp/nginx.pid ] && kill -0 "$(cat /tmp/nginx.pid)" 2>/dev/null || nginx -c "$ROOT/nginx.conf"

# ── 6. Forge, loopback only, credentialed ────────────────────────────────────
if ! curl -sf -m 3 -o /dev/null -u "$FORGE_API_AUTH" http://127.0.0.1:7860/internal/ping; then
    cd "$ROOT/forge-neo"
    # Forge's launcher installs what requirements.txt leaves out (gradio and a few
    # more) with uv, as on clxbox; torch is already in the venv, so it is left alone.
    # Forge prints its whole command line at boot; the credential is masked before the
    # line reaches the log, which nginx serves at /forge.log.
    # With --uv, Forge's "python -m pip" is uv, which installs into $VIRTUAL_ENV.
    VIRTUAL_ENV="$ROOT/venv" PATH="$ROOT/venv/bin:$PATH" \
    FORGE_API_AUTH="$FORGE_API_AUTH" setsid nohup bash -o pipefail -c '"$0" launch.py -f --uv \
          --server-name 127.0.0.1 --port 7860 --api --api-auth "$FORGE_API_AUTH" \
          --disable-extra-extensions --sage --cuda-malloc </dev/null 2>&1 \
          | sed -u "s/--api-auth [^ ]*/--api-auth <hidden>/g"' "$ROOT/venv/bin/python" \
          >>"$ROOT/forge.log" 2>&1 &
    sleep 5
    for i in $(seq 1 120); do
        curl -sf -m 3 -o /dev/null -u "$FORGE_API_AUTH" http://127.0.0.1:7860/internal/ping && break
        pgrep -f "launch.py -f" >/dev/null || stop "Forge exited at boot; see $ROOT/forge.log"
        sleep 5
    done
fi
curl -sf -m 3 -o /dev/null -u "$FORGE_API_AUTH" http://127.0.0.1:7860/internal/ping \
    || stop "Forge did not answer; see $ROOT/forge.log"
curl -sf -m 3 -o /dev/null http://127.0.0.1:8000/healthz || stop "nginx does not reach Forge"
echo "stage: ready for renders after $(mins) min as ${NODE_NAME:-a node off the tailnet}"
