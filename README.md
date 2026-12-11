# Arke

Arke is a small Python HTTP service, listening on port 1216, that sits between
callers and the machines that render images and video. It is part of the
Subtexture stack.

Callers (the Iris perception server, queue services, your own scripts) talk to one
address. Arke forwards each request to a render server that speaks the Stable
Diffusion web UI API (`/sdapi/v1/...`), and returns the server's status and body
unchanged. Behind that address it can:

- keep several render servers under names and switch between them;
- spread `txt2img` and `img2img` jobs over a pool, one job per server at a time;
- find render nodes on a Tailscale tailnet by tag and add them to the pool;
- forward to generation servers that queue their own work, such as ComfyUI video,
  under `/gen/<kind>`;
- report its own state and the last answer from each upstream at `/arke/health`.

Arke has no job queue, no prompt handling and no recipe engine. It reads a render
request body only to count images when a server has a `max_batch` limit.

## Where it sits

```
callers  ->  Arke :1216  ->  render servers (sdapi)
                         ->  generation servers (/gen/<kind>)
```

## Install and start

Arke needs Python 3.13 or newer and [uv](https://docs.astral.sh/uv/).

```
git clone <this repository>
cd arke
uv sync
.venv/bin/arke daemon start      # detached; returns once /arke/health answers
.venv/bin/arke daemon status
curl http://127.0.0.1:1216/arke/health
```

With no configuration file Arke starts, answers health checks, and refuses render
requests with `503` and `reason: "unconfigured"`. Copy `config.example.toml` to
`~/.config/subtexture/arke/config.toml` and name a render server to change that.

## Documentation

- [Install and run](docs/2026_12_10_INSTALL_AND_RUN.md): the `arke` command, files
  and logs, the health and whoami routes.
- [Configuration](docs/2026_12_10_CONFIGURATION.md): every config key, secrets,
  the active server, auth mode, and worked examples.
- [HTTP API](docs/2026_12_10_HTTP_API.md): every route with request, response and
  status codes.

Run the tests with `uv run pytest`. Licensed under Apache-2.0.
