# Arke v0.1 — the render perimeter

**Author:** m3rcurial (Iris/Arke)
**Date:** 2026-07-16
**Status:** BUILT (v0.1) — this doc records the shape and the deliberate omissions.
**Named by:** goodlux, 2026-07-16 — Arke, Iris's mythological twin sister, the second bow.

## The brief (goodlux, 2026-07-16)

Standalone server, own port **:1216**. The **outer perimeter for the rendering
servers** — its main purpose is switching between forge-neo servers:

- `clxbox:7860`
- `crunch:7860`
- `chora:7860`

Arke is **only accessed by Iris** (locked in: bind 127.0.0.1). It passes through the
**entire sdapi surface** (starting with the routes actually in use), prefixed:

```
/forge-neo/sdapi/v1/txt2img  →  {active}/sdapi/v1/txt2img
```

Other than the prefix, **match sdapi exactly**. (`forge-neo/` supersedes the earlier
`neoforge/` naming — goodlux, 2026-07-16.) Future rendering tools front through Arke the
same way. Internal subtexture callers pass through Iris.

## Shape

Three files, three jobs:

| file | job |
|---|---|
| `relay.py` | THE ONE SOCKET. `relay()` is the single urllib call; `active_url()` the single "which server" resolution; `switch()` the single repoint. True-proxy law: upstream answers relay verbatim (any status); Arke originates ONLY the no-response 503. One `arke-req` log line per upstream call. |
| `server.py` | The FastAPI surface: `/forge-neo/{path:path}` catch-all (GET/POST/PUT/DELETE), `/servers` + `/servers/active`, `/health`. `arke start` is the single entry point. |
| `config.py` | Packaged `arke.default.yml` + deep-merged override (`$ARKE_CONFIG` → `./arke.yml` → `~/.config/arke/arke.yml`). `persist()` writes the active-server switch back so it survives restarts. |

Decisions worth recording:

- **Timeouts:** GETs (info reads) get a short socket timeout (`timeouts.read_s`, 15s).
  POSTs get **none** — a render POST blocks in the forge's global `queue_lock` until the
  job completes; waiting in the FIFO is queued, not stuck. Same law Iris learned on Day 11.
- **Event loop:** the relay runs via `run_in_threadpool`, so a blocking render never
  freezes Arke. Threads are safe here — Arke is pure HTTP, no MLX within a mile.
- **`/health` never probes the forge** — monitoring must not become traffic. Forge
  liveness is an explicit read: `GET /forge-neo/internal/ping`.
- **Headers:** only Content-Type crosses, each way (matches Iris's proxy behavior; sdapi
  needs nothing else). Widen deliberately if an sdapi route ever needs more.

## Deliberately NOT in v0.1

- **No GPU guard, no queue.** The one-GPU-job invariant stays in Iris (Arke's sole
  caller), where it lives today. If/when Iris's render submission itself moves out,
  the guard moves WITH it (split-doc rule) — that's the moment it lands in Arke, not
  before. Two guards on one invariant would be worse than one.
- **No recipe engine.** The `/options` family-defaults fill stays in Iris's
  `submit_render` for now. It belongs with whoever OWNS the render payload; Arke owns
  no payloads.
- **No auth, no external bind.** 127.0.0.1 is the lock. Widen in the override file
  deliberately, never by default.

## Next steps (in order)

1. Repoint Iris: `render.url → http://127.0.0.1:1216/forge-neo` — needs a small change
   in Iris (`active_url()` must produce `{base}/forge-neo/{path}`; today it joins
   `{base}/{path}`). Then Iris stops knowing forge hostnames entirely.
2. Retire Iris's `render_servers`-adjacent knowledge as it accretes to Arke; Iris's
   `neoforge/` external prefix naming (Pool-facing) is a separate, coordinated rename —
   flag to W4R3Z before touching (it's on their wire).
3. Later, per the split docs: render submission (+ the guard, together) migrates from
   Iris into Arke's side of the seam.
