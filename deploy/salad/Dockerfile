# salad-forge — forge-neo + Krea2 V2 models, baked, for SaladCloud nodes.
# Build happens on a throwaway RunPod pod with bare kaniko (see RUNBOOK.md).
#
# CRITICAL: the base image is THE SAME image the build pod runs. Bare kaniko
# unpacks the base over the pod's live filesystem without cleaning it first;
# with a foreign base (debian-on-ubuntu) the leftover host files form a
# chimera that fails one library at a time (measured: dpkg statoverride, then
# glibc 2.36-vs-2.38). Base == host makes the extraction an identity
# operation and the whole failure class vanishes. If the pod image changes,
# change this FROM to match it.
#
# Everything identifying is deliberately absent: neutral names, no env vars
# carrying account info, only public code and public model weights inside.

FROM runpod/pytorch:1.0.2-cu1281-torch280-ubuntu2404

# socat bridges Salad's IPv6-only gateway to forge's IPv4 bind (the one
# integration landmine — see Soul/Exploration/salad-render-trial.md).
RUN apt-get update && apt-get install -y --no-install-recommends \
        socat libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# The production commit, verbatim from the proven RunPod volume fill.
RUN git clone https://github.com/Haoming02/sd-webui-forge-classic.git forge-neo \
    && cd forge-neo && git checkout f27709a4

WORKDIR /app/forge-neo

# cu128 torch (no-op if the base already satisfies it), then forge's pinned
# requirements. launch.py re-verifies at first boot and skips what's present.
RUN pip install --no-cache-dir torch torchvision --index-url https://download.pytorch.org/whl/cu128 \
    && pip install --no-cache-dir -r requirements_versions.txt

# Models: baked from the build context, hashes already verified pod-side.
COPY models/checkpoint/anatomyKrea2_turboV2FP8.safetensors models/Stable-diffusion/
COPY models/vae/qwen_image_vae.safetensors                 models/VAE/
COPY models/te/qwen3vl_4b_fp8_scaled.safetensors           models/text_encoder/

# Production config, verbatim fields from the working RunPod volume.
COPY config.json /app/forge-neo/config.json
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# 8000 = the IPv6 socat front door Salad's gateway connects to.
EXPOSE 8000
ENTRYPOINT ["/entrypoint.sh"]
