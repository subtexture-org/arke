#!/usr/bin/env python3
"""Build the one extra layer for the vanilla salad-forge image: stock Krea 2 Turbo as
the only checkpoint, a config that names it, and Punctum Steer at the pinned commit.

usage: make_vanilla_layer.py CHECKPOINT PUNCTUM_STEER_PY OUT.tar
Then: crane append -b <base image> -f OUT.tar -t <new image>. See RUNBOOK.md."""
import io, json, sys, tarfile

ckpt, steer, out = sys.argv[1], sys.argv[2], sys.argv[3]
F = "app/forge-neo"
mods = [f"/{F}/models/VAE/qwen_image_vae.safetensors",
        f"/{F}/models/text_encoder/qwen3vl_4b_fp8_scaled.safetensors"]
config = {
    "VERSION_UID": "PY313",
    "sd_model_checkpoint": "krea2_turbo_fp8_scaled.safetensors",
    "forge_preset": "krea",
    "forge_checkpoint_krea": "krea2_turbo_fp8_scaled.safetensors",
    "CLIP_stop_at_last_layers": 2,
    "forge_additional_modules": mods,
    "forge_additional_modules_krea": mods,
    "samples_save": False,
    "grid_save": False,
    "save_images_before_highres_fix": False,
    "save_incomplete_images": False,
    "enable_pnginfo": True,
}


def add_bytes(t, name, data, mode=0o644):
    i = tarfile.TarInfo(name); i.size = len(data); i.mode = mode; i.mtime = 0
    t.addfile(i, io.BytesIO(data))


def add_dir(t, name):
    i = tarfile.TarInfo(name); i.type = tarfile.DIRTYPE; i.mode = 0o755; i.mtime = 0
    t.addfile(i)


with tarfile.open(out, "w", format=tarfile.PAX_FORMAT) as t:
    for d in ("app", F, f"{F}/models", f"{F}/models/Stable-diffusion", f"{F}/extensions",
              f"{F}/extensions/punctum-steer", f"{F}/extensions/punctum-steer/scripts"):
        add_dir(t, d)
    # A whiteout removes the finetune from the image's filesystem, so no render can
    # select it by name on this node.
    add_bytes(t, f"{F}/models/Stable-diffusion/.wh.anatomyKrea2_turboV2FP8.safetensors", b"")
    i = t.gettarinfo(ckpt, f"{F}/models/Stable-diffusion/krea2_turbo_fp8_scaled.safetensors")
    i.mode, i.mtime, i.uid, i.gid, i.uname, i.gname = 0o644, 0, 0, 0, "root", "root"
    with open(ckpt, "rb") as f:
        t.addfile(i, f)
    add_bytes(t, f"{F}/config.json", json.dumps(config, indent=4).encode())
    add_bytes(t, f"{F}/extensions/punctum-steer/scripts/punctum_steer.py", open(steer, "rb").read())
print("layer written:", out)
