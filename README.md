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
  `POST /servers/active {"name": "crunch"}` repoints everything; the choice is kept in
  `~/.local/state/subtexture/arke/active.json`.
- **Perimeter**: only Iris calls Arke (bound to 127.0.0.1); Arke is the only thing that
  talks to the forges. Internal subtexture callers go through Iris.

## What it does since v0.2

- **The render pool**: GPU POSTs (txt2img / img2img) dispatch across `render_pool.enabled`
  plus every node `arke.discovery` finds on the tailnet, one job per backend at a time
  (the per-box lock lives here, where the backend is chosen). All busy → Arke's own 503
  `reason: busy`; a job no card can take in one pass is restaged as `batch_size × n_iter`
  on the biggest free card, or refused as `reason: oversize` when reshaping is off.
- **Discovery**: forge nodes join the tailnet with a tag; Arke admits each one as its own
  named backend once its `/healthz` answers, and reads the Salad group map to give each
  node its one true class tag (`max_batch_by_tag`, `speed_rank`).

## What it deliberately is not

No queueing, no recipe engine, no payload inspection beyond the image count of a GPU
POST. The `/options` family-defaults fill stays in Iris, its sole caller.

## Run

```
uv sync
.venv/bin/arke daemon start     # start detached; returns once health answers
.venv/bin/arke daemon status    # exit status 0 when running, 3 when not
.venv/bin/arke daemon stop      # end the running Arke and wait for it to exit
.venv/bin/arke daemon run       # serve in the foreground (`arke start` is the same)
```

Arke appends its log to `~/.local/state/subtexture/logs/arke.log`; at 50 MB the file
is renamed to `arke.log.1` and a new one begun. The pid is in
`~/.local/state/subtexture/run/arke.pid`. With `fleet_sampler.enabled` it also records
which Salad machines are up, every few minutes, into
`~/.local/state/subtexture/arke/fleet-samples.csv`; `scripts/fleet_report.py` turns
the log and that file into cost per image.

## Generation servers that queue their own work (`/gen`)

Video clips, and any later model whose jobs are slow and queued, are served through
`/gen/{kind}/pick/...` and `/gen/{kind}/on/{server}/...`: Arke keeps a table of which
servers answer, picks one, and forwards requests unread and unchanged. A new model is
a `gen.kinds` table in the config file. The contract and an example are at the top of
`src/arke/gen.py`; the caller's view is `iris/docs/2026_11_20_GEN_ROUTES.md`.
Tests: `.venv/bin/python -m unittest tests.test_gen`.

Config: packaged defaults with the user's file laid over them. The first of these
that exists is read: `$ARKE_CONFIG`, `./arke.yml`,
`$SUBTEXTURE_CONFIG_DIR/arke/config.toml`, `~/.config/subtexture/arke/config.toml`,
`~/.config/arke/config.toml`, `~/.config/arke/arke.yml`. `config.example.toml` lists
every key. Arke never writes its config file.

```
GET  /arke/health        Arke's state from memory: version, config file, servers and their last
                          outcome, gen kinds, two-hour counts (GET /health is the same body)
GET  /arke/whoami        who Arke takes the caller to be, from the bearer token
GET  /servers             named servers + active + pool + busy + discovered
POST /servers/active      switch, kept in the state directory
*    /forge-neo/{path}    the passthrough
```
