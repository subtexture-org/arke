# Arke

**Iris's twin, the second bow.** In the myths Arke is Iris's twin sister — the second,
fainter rainbow that stands just outside the bright one. Here she is the **outer
perimeter for the rendering servers**: a standalone passthrough on **:1216** that fronts
the forge-neo sdapi surface and switches between render servers at exactly one point.

Iris sees; Arke paints.

## What it does

- **Passthrough**: `/forge-neo/{anything}` relays verbatim to the active render server —
  method, query string, body, status code, response body, all untouched. Other than the
  `forge-neo/` prefix, the sdapi is matched exactly.
- **Switching**: named render servers (`clxbox` / `crunch` / `chora`) in config;
  `POST /servers/active {"name": "crunch"}` repoints everything, persisted.
- **Perimeter**: only Iris calls Arke (bound to 127.0.0.1); Arke is the only thing that
  talks to the forges. Internal subtexture callers go through Iris.

## What it deliberately is not (v0.1)

No queueing, no GPU guard, no recipe engine, no payload inspection. Arke is a dumb,
honest pipe — the one-GPU invariant and the `/options` family-defaults fill live in
Iris, its sole caller.

## Run

```
uv sync
.venv/bin/arke start
```

Config: packaged defaults + deep-merged override at `$ARKE_CONFIG` → `./arke.yml` →
`~/.config/arke/arke.yml`.

```
GET  /health              Arke liveness + current pointing (never probes the forge)
GET  /servers             named servers + active
POST /servers/active      switch, persisted
*    /forge-neo/{path}    the passthrough
```
