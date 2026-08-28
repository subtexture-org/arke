#!/usr/bin/env bash
# salad-forge entrypoint: VRAM guard -> IPv6 shim -> forge.
set -u

echo "=== salad-forge boot $(date -u +%FT%TZ) ==="
nvidia-smi || { echo "FATAL: no GPU visible"; exit 1; }

# VRAM guard: Krea2 V2 FP8 needs a real 24GB-class card. A node lying about
# VRAM is the one failure the pipeline's armor does NOT cover (silent
# corruption), so refuse to serve and let Salad reallocate us elsewhere.
MIN_VRAM_MIB="${MIN_VRAM_MIB:-20000}"
vram=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits | head -1 | tr -d ' ')
if [ "${vram:-0}" -lt "$MIN_VRAM_MIB" ]; then
    echo "FATAL: node VRAM ${vram}MiB < required ${MIN_VRAM_MIB}MiB — refusing, reallocate me"
    exit 1
fi
echo "VRAM ok: ${vram}MiB"

# Salad's gateway speaks IPv6 to the container; forge binds IPv4.
socat TCP6-LISTEN:8000,fork,reuseaddr TCP4:127.0.0.1:7860 &

cd /app/forge-neo
# Same launch shape as the proven boxes; --sage only if sageattention imports
# (it may not be installable at build time for every wheel matrix — degraded
# is not broken, plain attention still renders).
SAGE_FLAG=""
python -c "import sageattention" 2>/dev/null && SAGE_FLAG="--sage"
echo "launching forge (sage: ${SAGE_FLAG:-off})"
exec python launch.py -f --listen --port 7860 --api $SAGE_FLAG
