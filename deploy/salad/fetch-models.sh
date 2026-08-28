#!/usr/bin/env bash
# Downloads the three model files into ./models/ and verifies every SHA-256
# against the values proven on the production RunPod volume.
#
# Usage:  CIVITAI_TOKEN=<token> ./fetch-models.sh
# The token is passed via environment for the ONE checkpoint download and is
# never written to disk; VAE and text encoder are public HuggingFace files.
set -euo pipefail

: "${CIVITAI_TOKEN:?set CIVITAI_TOKEN in the environment for the checkpoint download}"

mkdir -p models/checkpoint models/vae models/te

CKPT=models/checkpoint/anatomyKrea2_turboV2FP8.safetensors
VAE=models/vae/qwen_image_vae.safetensors
TE=models/te/qwen3vl_4b_fp8_scaled.safetensors

SHA_CKPT=4157f5328bf032b216e86fad9ce6347078b774a6bb98ea8c75c7ba9cadc15815
SHA_VAE=a70580f0213e67967ee9c95f05bb400e8fb08307e017a924bf3441223e023d1f
SHA_TE=54bd5144df0bbc25dd6ccadfcb826b521445a1b06ae5a42570bdd2974ca87094

[ -f "$CKPT" ] || curl -fL --retry 3 -o "$CKPT" \
    "https://civitai.red/api/download/models/3112108?type=Model&format=SafeTensor&token=${CIVITAI_TOKEN}"

[ -f "$VAE" ] || curl -fL --retry 3 -o "$VAE" \
    "https://huggingface.co/Comfy-Org/Qwen-Image_ComfyUI/resolve/main/split_files/vae/qwen_image_vae.safetensors"

[ -f "$TE" ] || curl -fL --retry 3 -o "$TE" \
    "https://huggingface.co/Comfy-Org/Krea-2/resolve/main/text_encoders/qwen3vl_4b_fp8_scaled.safetensors"

echo "verifying hashes..."
echo "${SHA_CKPT}  ${CKPT}" | sha256sum -c -
echo "${SHA_VAE}  ${VAE}"   | sha256sum -c -
echo "${SHA_TE}  ${TE}"     | sha256sum -c -
echo "all three verified ✓"
