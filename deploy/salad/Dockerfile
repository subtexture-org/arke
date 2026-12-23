# salad-forge: forge-neo with its models baked in, for SaladCloud nodes.
# Build happens on a throwaway RunPod pod with bare kaniko (see RUNBOOK.md).
#
# The base image must be the same image the build pod runs. Bare kaniko unpacks
# the base over the pod's live filesystem without cleaning it first; with a
# different base the leftover host files mix two distributions and the build
# fails one library at a time. If the pod image changes, change this FROM to
# match it.
#
# Nothing identifying is in the image: neutral names, no environment variables
# carrying account details, only public code and public model weights.

FROM runpod/pytorch:1.0.2-cu1281-torch280-ubuntu2404

# nginx is the allowlisting front on :8000 (seven sdapi paths, see
# nginx.conf.template). gettext-base supplies envsubst for nginx's one secret.
# tailscale (static build, pinned) lets the node join the tailnet from inside the
# container in userspace mode, so Arke reaches it directly with no public gateway.
ARG TAILSCALE_VERSION=1.102.3
RUN apt-get update && apt-get install -y --no-install-recommends \
        nginx gettext-base ca-certificates curl libgl1 libglib2.0-0 \
    && curl -fsSL "https://pkgs.tailscale.com/stable/tailscale_${TAILSCALE_VERSION}_amd64.tgz" \
       | tar -xz -C /tmp \
    && install -m 0755 /tmp/tailscale_${TAILSCALE_VERSION}_amd64/tailscale  /usr/local/bin/tailscale \
    && install -m 0755 /tmp/tailscale_${TAILSCALE_VERSION}_amd64/tailscaled /usr/local/bin/tailscaled \
    && rm -rf /tmp/tailscale_* /var/lib/apt/lists/*

WORKDIR /app

# The production commit, verbatim from the proven RunPod volume fill.
RUN git clone https://github.com/Haoming02/sd-webui-forge-classic.git forge-neo \
    && cd forge-neo && git checkout f27709a4

WORKDIR /app/forge-neo

# cu128 torch (no-op if the base already satisfies it), then forge's pinned
# requirements. launch.py re-verifies at first boot and skips what's present.
RUN pip install --no-cache-dir torch torchvision --index-url https://download.pytorch.org/whl/cu128 \
    && pip install --no-cache-dir -r requirements.txt

# The Punctum Steer extension, at a pinned commit of the public punctum repo, so a
# render that names it in alwayson_scripts works on a rented node as on a local one.
ARG PUNCTUM_REF=ee713c1163f070bbaf57b03521788d9ade05d582
RUN git clone https://github.com/subtexture-org/punctum.git /tmp/punctum \
    && git -C /tmp/punctum checkout ${PUNCTUM_REF} \
    && mkdir -p /app/forge-neo/extensions/punctum-steer \
    && cp -r /tmp/punctum/extensions/punctum-steer/scripts /app/forge-neo/extensions/punctum-steer/ \
    && rm -rf /tmp/punctum /app/forge-neo/extensions/punctum-steer/scripts/__pycache__

# Models: baked from the build context, hashes already verified pod-side.
COPY models/checkpoint/anatomyKrea2_turboV2FP8.safetensors models/Stable-diffusion/
COPY models/vae/qwen_image_vae.safetensors                 models/VAE/
COPY models/te/qwen3vl_4b_fp8_scaled.safetensors           models/text_encoder/

# Production config, verbatim fields from the working RunPod volume.
COPY config.json /app/forge-neo/config.json
COPY nginx.conf.template /etc/nginx/forge.conf.template
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# 8000 = nginx; forge itself is loopback-only.
EXPOSE 8000
ENTRYPOINT ["/entrypoint.sh"]
