#!/usr/bin/env bash
# salad-forge v2.2 entrypoint — VRAM guard, tailnet join, allowlisting proxy, forge.
#
# What changed from v2.1 (2026-09-02, the lock-down):
#   - forge binds 127.0.0.1 and demands --api-auth; nothing reaches it but nginx
#   - nginx on :8000 passes seven sdapi paths and 404s the rest (nginx.conf.template)
#   - the node joins the tailnet (userspace tailscaled, no /dev/net/tun) so Arke
#     addresses it directly over WireGuard and the Salad gateway can stay OFF
# Required env (set on the Salad container group):
#   FORGE_API_AUTH  user:pass — the sdapi credential Arke sends (render_discovery.api_auth)
#   TS_AUTHKEY      a tag-scoped, ephemeral, reusable tailnet auth key (see RUNBOOK)
# Optional:
#   TS_TAG          tag to advertise (default tag:forge; must be in the auth key's tags)
#   MIN_VRAM_MIB    refuse nodes below this (default 20000)
set -u
echo "=== salad-forge v2.2 boot $(date -u +%FT%TZ) ==="

nvidia-smi || { echo "FATAL: no GPU visible"; exit 1; }
MIN_VRAM_MIB="${MIN_VRAM_MIB:-20000}"
vram=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits | head -1 | tr -d ' ')
if [ "${vram:-0}" -lt "$MIN_VRAM_MIB" ]; then
    echo "FATAL: node VRAM ${vram}MiB < required ${MIN_VRAM_MIB}MiB — refusing, reallocate me"
    exit 1
fi
echo "VRAM ok: ${vram}MiB"

: "${FORGE_API_AUTH:?FATAL: FORGE_API_AUTH (user:pass) is required — the sdapi refuses without it}"

# ── tailnet ──────────────────────────────────────────────────────────────────
if [ -n "${TS_AUTHKEY:-}" ]; then
    mkdir -p /var/lib/tailscale /run/tailscale
    TS_SOCK=/run/tailscale/tailscaled.sock
    tailscaled --tun=userspace-networking \
               --state=/var/lib/tailscale/tailscaled.state \
               --socket="$TS_SOCK" >/tmp/tailscaled.log 2>&1 &
    for i in $(seq 1 30); do
        tailscale --socket="$TS_SOCK" status >/dev/null 2>&1 && break; sleep 1
    done
    # The hostname IS the pool name Arke sees. Salad injects SALAD_MACHINE_ID; the
    # container hostname is a fallback. Tailscale caps hostnames at 63 chars.
    TS_HOST="forge-${SALAD_MACHINE_ID:-$(hostname)}"; TS_HOST="${TS_HOST:0:63}"
    if ! tailscale --socket="$TS_SOCK" up \
            --authkey="$TS_AUTHKEY" --hostname="$TS_HOST" \
            --advertise-tags="${TS_TAG:-tag:forge}" \
            --accept-dns=false --accept-routes=false; then
        echo "FATAL: tailscale up failed"; tail -20 /tmp/tailscaled.log; exit 1
    fi
    echo "tailnet: $(tailscale --socket="$TS_SOCK" ip -4) as ${TS_HOST}"
else
    echo "WARN: TS_AUTHKEY unset — not joining a tailnet; reachable only through the"
    echo "      Salad gateway if one is enabled on this group"
fi

# ── the allowlisting proxy ───────────────────────────────────────────────────
export FORGE_API_AUTH_B64
FORGE_API_AUTH_B64="$(printf '%s' "$FORGE_API_AUTH" | base64 -w0)"
envsubst '${FORGE_API_AUTH_B64}' < /etc/nginx/forge.conf.template > /etc/nginx/forge.conf
unset FORGE_API_AUTH_B64
nginx -t -c /etc/nginx/forge.conf || { echo "FATAL: nginx config"; exit 1; }
nginx -c /etc/nginx/forge.conf -g 'daemon off;' &

# ── forge, loopback only, credentialed ───────────────────────────────────────
cd /app/forge-neo
# sageattention is baked into the image (Dockerfile.layered); --sage makes forge use it
# and --cuda-malloc takes the allocator hint forge prints at boot. Without --sage forge
# silently falls back to PyTorch attention, which is several times slower on every card.
# Forge's own console output (the s/it progress bars) is the speed metric. It is kept
# in /var/log/forge.log and served read-only at :8000/forge.log behind the same
# credential, so it can be read from the tailnet instead of only in Salad's portal.
printf '%s:%s\n' "${FORGE_API_AUTH%%:*}" "$(openssl passwd -apr1 "${FORGE_API_AUTH#*:}")" > /etc/nginx/.htpasswd
chmod 644 /etc/nginx/.htpasswd
export FORGE_API_AUTH
echo "launching forge (sage + cuda-malloc) on 127.0.0.1:7860, api-auth on; console -> /var/log/forge.log"
exec bash -o pipefail -c 'python launch.py -f --server-name 127.0.0.1 --port 7860 \
     --api --api-auth "$FORGE_API_AUTH" \
     --disable-extra-extensions --sage --cuda-malloc 2>&1 | tee -a /var/log/forge.log'
