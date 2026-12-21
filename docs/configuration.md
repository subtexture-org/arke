# Configuration

Arke reads one TOML file laid over packaged defaults. Every key is optional. With no
file, Arke listens on `127.0.0.1:7407`, answers `/arke/health`, and refuses renders
with `503` and `reason: "unconfigured"`. `config.example.toml` in the repository
lists every key with a placeholder value.

Arke never writes its config file. `arke config show` prints every value in effect,
marks the ones the config file or the stack file set, and lists what a control last
chose. `arke config check` reports a top-level key Arke does not read, an address that
is not a URL, an `active` that names no server, a machine or clip server that cannot
work as written, and a credential file that is not there; it exits 1 when any of those
is an error. Both read files only and work while Arke is stopped.

## Where the file is looked for

The first of these that exists is read. The rest are ignored.

1. `$ARKE_CONFIG` (a path; `.toml`, or anything else read as YAML). If it names a
   file that does not exist, Arke warns and continues down the list.
2. `./arke.yml` in the working directory.
3. `$SUBTEXTURE_CONFIG_DIR/arke/config.toml`
4. `~/.config/subtexture/arke/config.toml` (the normal place)
5. `~/.config/arke/config.toml`
6. `~/.config/arke/arke.yml` (an older YAML form with the same keys)

The file is merged over the packaged defaults table by table: tables merge key by
key, and scalars and lists replace. A file therefore states only what it changes. The
defaults name no servers, so your file is the whole list of render servers and
generation kinds. `/arke/health` shows which file is in use as `configFile`.

Config is read once at start. Restart Arke after editing it
(`arke daemon restart`). The exception is `auth_mode`, which is re-read about every
two seconds (see below).

## Top-level keys

| Key | Default | Meaning |
| --- | --- | --- |
| `active` | `""` | Name of the render server that non-pooled requests go to. |
| `tailscale_bin` | `tailscale` on `PATH` | Path to the tailscale command, used for `render_discovery` and tailnet-based `gen` servers. |

## `[server]`

| Key | Default | Meaning |
| --- | --- | --- |
| `bind` | `"127.0.0.1"` | Address to listen on. |
| `port` | see below | Port to listen on. |

If `server.port` is unset, Arke uses `[ports] arke` from
`~/.config/subtexture/config.toml` (the stack-wide file), and otherwise 7407. In
permissive auth mode anyone who can reach the port can use Arke, so leave `bind` on
the loopback address unless `auth_mode` is `enforced`.

## Render servers

```toml
[render_servers]
gpu-box = "http://gpu-box.example:7860"
second-box = "http://192.0.2.10:7860"
```

Each entry is a name and the root URL of a server speaking the Stable Diffusion web
UI API. The name is what you use in `active`, `render_pool.enabled`, and
`POST /servers/active`. Servers found by discovery are added to this set under their
tailnet hostname; if a discovered name matches a configured one, the configured one
wins.

### Per-server credentials and headers

Credentials are never written in the config file. Each is a file holding the secret
(see Secrets below). These tables apply to the named server only.

```toml
# user:password, sent as HTTP Basic
[render_server_auth_files]
second-box = "second-box-auth"

# header name -> file holding its value
[render_server_header_files.second-box]
X-Api-Key = "second-box-api-key"

# non-secret extra headers
[render_server_headers.second-box]
X-Example-Header = "value"

# the most images (batch_size x n_iter) one request may ask of this server
[render_server_limits.second-box]
max_batch = 2
```

A credential written inline in a config value still works, but Arke logs a warning
naming the key and the secrets folder. A literal header whose name contains
`authorization`, `cookie`, `key`, `token`, `secret` or `password` triggers that
warning. These credentials are also sent on the health probe.

### `[timeouts]`

| Key | Default | Meaning |
| --- | --- | --- |
| `read_s` | `15` | Seconds a GET through `/forge-neo` may take. POST, PUT and DELETE have no timeout, so a render waits for its turn on the server. |

### `[health]`

| Key | Default | Meaning |
| --- | --- | --- |
| `probe_seconds` | `10` | Every this many seconds, Arke sends each server in `[render_servers]` one GET and records whether it answered. `0` turns the probe off. |
| `probe_path` | `"/internal/ping"` | The path requested. |

## The pool

```toml
[render_pool]
enabled = ["gpu-box", "second-box"]
order = "best_fit"
reshape = true

[render_pool.speed_rank]
gpu-box = 1
"tag:render-small" = 2
```

`txt2img` and `img2img` POSTs through `/forge-neo` are dispatched across the pool.
Each server holds one job at a time; a server never receives two GPU jobs from Arke
at once. Without `enabled`, every job goes to the active server. Discovered nodes
join the pool after the configured members unless `render_discovery.tailscale.pool`
is `false`. Names in `enabled` that are not known servers are skipped.

`order` decides which free server is tried first:

- `best_fit` (default): the server with the smallest `max_batch` that can take the
  job goes first; servers with no limit go last. Small jobs land on small servers and
  large servers stay free.
- `fastest`: servers sorted by `speed_rank` (lower is faster), then by smaller
  `max_batch`. `speed_rank` keys are a server name or a tailnet tag; a server with no
  rank goes last. A node with several ranked tags takes the lowest rank.
- `pool`: the order of `enabled`.

An unknown value logs one warning and is treated as `best_fit`.

When no free server can take a job's image count in one pass, `reshape = true`
(the default) restages it on the free server with the largest `max_batch` as several
passes: Arke rewrites `batch_size` and `n_iter` so their product is unchanged and
`batch_size` fits (6 images on a limit of 3 becomes 3 x 2; a prime count such as 5
on a limit of 3 becomes 1 x 5). Nothing else in the body changes, and the server
returns one response with all images. With `reshape = false`, a job that no server
in the pool could ever take as written is refused with `503` and
`reason: "oversize"`; a job that fits somewhere but all fitting servers are busy gets
`reason: "busy"`.

A job's image count is read from the request body only when some pool server has a
`max_batch`. A body that cannot be parsed counts as unsized and never goes to a
server that has a limit. Upscale (`/sdapi/v1/extra-single-image`) always goes to the
active server, under that server's job lock.

## Worked examples

Each goes in `~/.config/subtexture/arke/config.toml`.

### One local render server

```toml
active = "local"

[render_servers]
local = "http://127.0.0.1:7860"
```

Restart, then check: `arke daemon restart && arke daemon status`. Send requests to
`http://127.0.0.1:7407/forge-neo/sdapi/v1/txt2img`. A pool is not needed: with none,
every job goes to the active server, still one at a time.

### Two servers in a pool

```toml
active = "gpu-box"

[render_servers]
gpu-box = "http://gpu-box.example:7860"
second-box = "http://192.0.2.10:7860"

[render_server_auth_files]
second-box = "second-box-auth"

[render_server_limits.second-box]
max_batch = 2

[render_pool]
enabled = ["gpu-box", "second-box"]
order = "best_fit"
```

Create `second-box-auth` under the secrets folder first. With these settings, a job
of at most two images goes to `second-box` when it is free, because it has the
smaller limit; larger jobs go to `gpu-box`. When both are busy a render request
gets `503` with `reason: "busy"`, which a caller can retry. `GET /servers` shows
which servers hold a job.

### A render node found by tailnet tag

Tag the node on your tailnet (for example `tag:render`), and run a proxy on it that
serves `/healthz` and the sdapi on one port, with the same login for both.

```toml
[render_discovery.tailscale]
tag = "tag:render"
port = 8000
api_auth_file = "render-node-auth"
max_batch = 3
```

Put `user:password` in `~/.config/subtexture/secrets/render-node-auth`. Arke finds
the node by hostname, admits it when `/healthz` answers 200, and adds it to the
pool. Check `discovered` in `/arke/health` for each node's `online`, `ready`, `tags`
and `error`.

### A ComfyUI video server under `/gen`

```toml
[gen.kinds.video]
api = "comfyui"
probe_path = "/queue"
queue_fields = { running = "queue_running", pending = "queue_pending" }

[gen.kinds.video.servers.gpu-box]
url = "http://gpu-box.example:8188"
info = { max_seconds = 15 }
```

Submit work with `POST /gen/video/pick/prompt`. Arke picks the server with the
shortest queue and names it in the `X-Arke-Server` response header. Send the rest of
that job (status polls, fetching the output) to
`/gen/video/on/<that server>/...`. To use a rented machine instead of a fixed URL,
replace the server table with
`tailscale = { hostname_prefix = "video-", port = 8000 }` and `auth_file`.

## Tailnet discovery

```toml
[render_discovery.tailscale]
tag = "tag:render"
port = 8000
api_auth_file = "render-node-auth"
pool = true
max_batch = 3
refresh_seconds = 15
```

Discovery is off unless this table exists. Arke runs `tailscale status --json`,
takes the online peers carrying `tag`, and admits each one under its hostname once
`http://<node-ip>:<port>/healthz` answers 200. A node that is online but not yet
healthy is listed in `discovered` but not used. A ready node is dropped after two
consecutive missed health checks. If `tag` is omitted, Arke looks for `tag:forge`.

| Key | Default | Meaning |
| --- | --- | --- |
| `tag` | `tag:forge` | Tailnet tag a machine must carry. |
| `port` | `8000` | Port on each node. |
| `api_auth_file` | none | File with `user:password`, sent to nodes as HTTP Basic. |
| `pool` | `true` | `false`: nodes are addressable by name but not pool members. |
| `max_batch` | none | Image limit for each node. |
| `max_batch_by_tag` | none | Table of tag to limit. The first of a node's tags with an entry wins over `max_batch`. |
| `refresh_seconds` | `15` | Seconds between passes (minimum 5). |
| `headers`, `header_files` | none | Extra headers for every discovered node (literal, and header name to secret file). |

For SaladCloud group tags, see the appendix at the end.

If `tailscale` is missing or fails, Arke keeps the last good set of nodes and
records the error under `discovered.error`; statically configured servers are
unaffected. A peer set older than three minutes is treated as empty.

## Generation servers: `[gen]`

```toml
[gen]
probe_seconds = 15
forward_timeout_s = 300
```

| Key | Default | Meaning |
| --- | --- | --- |
| `probe_seconds` | `15` | Seconds between probes of every generation server. |
| `forward_timeout_s` | `300` | The longest one forwarded call may take. Raise it for a distant server that receives uploads slowly. |

One table per kind, `[gen.kinds.<kind>]`:

| Key | Meaning |
| --- | --- |
| `api` | Told to callers in `GET /gen`; Arke does not act on it. |
| `probe_path` | Required. A GET path; any 200 means the server is up. |
| `queue_fields` | Optional. `{ running = "...", pending = "..." }`: names of fields in the probe's JSON holding the queue (a list or a number). Used to pick the least busy server. |
| `forward` | Default `true`. `false` makes the kind a listing: `GET /gen/<kind>` works, while `pick` and `on` answer 404 and name `send_to`. |
| `send_to` | Told to callers when `forward` is `false`. |

Servers of a kind are `[gen.kinds.<kind>.servers.<name>]`, each with either a fixed
`url` or a `tailscale = { hostname_prefix = "...", port = N }` (or `tag = "..."`)
table that stands for every online tailnet machine matching it, listed under its own
hostname. Optional on both: `auth_file` (`user:password`, sent as HTTP Basic) and
`info` (a table relayed to callers as written).

## Machines that run one server at a time: `[machines]`

A machine with one GPU can often run a picture server or a clip server, not both.
Describe it here and Arke offers a control, `machine.<name>.use`, that makes the
change: `arke set machine.gpu-box.use clips`, or the same from a page. Nobody edits
this file to switch.

```toml
[machines.gpu-box]
label = "GPU box"
ssh = ["ssh", "-o", "BatchMode=yes", "gpu-box"]
wait_idle_s = 600
start_timeout_s = 180

[machines.gpu-box.uses.pictures]
label = "Pictures (in the pool)"
start = "cd ~/forge && (nohup ./start.sh >> forge.log 2>&1 &)"
stop = "pkill -f forge/launch.py"
probe = "http://192.0.2.10:7860/sdapi/v1/progress"
render_server = "gpu-box"

[machines.gpu-box.uses.clips]
label = "Clips (in the pool)"
start = "~/comfy/start.sh"
stop = "pkill -f comfy/main.py"
probe = "http://192.0.2.10:8188/queue"
queue_fields = { running = "queue_running", pending = "queue_pending" }

[machines.gpu-box.uses.mine]
label = "Clips, for my own use (not in the pool)"
as = "clips"
pooled = false
```

| Key | Default | Meaning |
| --- | --- | --- |
| `label` | the name | What the control is called. |
| `ssh` | none, required | The command that reaches the machine, as a list. Each `start` or `stop` is added as one more argument. It must work with no password prompt. |
| `wait_idle_s` | `600` | How long a change waits for the work in hand. When it runs out the change fails and nothing is stopped. |
| `start_timeout_s` | `180` | How long a started server may take to answer its probe. |
| `uses.<use>.label` | the name | The choice as a person reads it. |
| `uses.<use>.start`, `.stop` | required | Commands run on the machine. `start` must return, so put a server in the background. |
| `uses.<use>.probe` | required | A URL; `GET` answering 200 means the server is up. |
| `uses.<use>.render_server` | none | The render server this use is. A change away from it waits for its render and lets no new one start. |
| `uses.<use>.queue_fields` | none | Where the probe's JSON holds the jobs running and waiting, as for `[gen]`. A change away waits until both are empty. |
| `uses.<use>.as` | none | Another use whose server this one is. Moving between the two stops and starts nothing. |
| `uses.<use>.pooled` | `true` | `false` marks the use that offers the server to nobody. A server found running that no control started counts as this use. |

`off` is always a choice. The commands come from this file only; a request names a
use and never a command.

A use is offered to callers by what refers to it. A generation server with `when` is
in its kind's table only while its machine is on that use:

```toml
[gen.kinds.ltx.servers.gpu-box]
url = "http://192.0.2.10:8188"
when = { machine = "gpu-box", use = "clips" }
```

A render server needs no `when`: while its machine is on another use it does not
answer, and the pool passes over it as it does any server that is down.

## Rented groups a person can start and stop: `[rented_groups]`

A rented group costs money while it runs. List one here and Arke offers a control,
`group.<name>.run`, that shows its hourly price, starts or stops it at the provider,
and reports what the provider says: stopped, asked to run with machines being found,
or running with how many are up.

```toml
[rented_groups]
org = "my-org"
project = "my-project"
api_key_file = "salad-api-key"
refresh_seconds = 30

[rented_groups.groups.forge-big]
label = "Rented picture servers"
capability = "pictures"
```

| Key | Default | Meaning |
| --- | --- | --- |
| `org`, `project` | required | The SaladCloud organization and project the groups are in. |
| `api_key_file` | required | A file holding the API key; see Secrets. |
| `refresh_seconds` | `30` | How often the listed groups are read. |
| `groups.<name>` | none | One table per group, named as the provider names it. Only listed groups are read or changed. |
| `groups.<name>.label` | the name | What the control is called. |
| `groups.<name>.capability` | `rented` | The row a page puts the control on. |

Arke starts or stops a group only when its control is changed, and it stores nothing:
the state is the provider's. The price shown is the provider's GPU price for the
group's priority, averaged over its GPU classes and multiplied by its replicas. CPU
and memory add a little that is not counted.

Machines in a running group are found by tailnet discovery as before; this section
only starts and stops them.

## Secrets

Every credential key ends in `_file` or lives in a `*_files` table. Its value is the
path of a file containing the secret; surrounding whitespace is stripped.

- A bare name such as `"render-node-auth"` is looked up in
  `~/.config/subtexture/secrets/` (more precisely `<config dir>/secrets/`).
- An absolute path or a `~` path is used as written.

Keep the folder mode `0700` and each file `0600`. Arke warns once for a secret file
that group or others can read. A file that is missing or empty is skipped with a
warning; the server it was for will be reached without that credential, or, for a
`gen` server with an unreadable `auth_file`, reported as down. Secret values are
never logged.

```
mkdir -p ~/.config/subtexture/secrets && chmod 700 ~/.config/subtexture/secrets
printf 'user:password' > ~/.config/subtexture/secrets/second-box-auth
chmod 600 ~/.config/subtexture/secrets/second-box-auth
```

## The active server

`active` in the config sets the initial active server. `POST /servers/active
{"name": "<server>"}` changes it while Arke runs and records the choice in
`<state>/arke/active.json`, which also records the config's `active` at that moment.
It never rewrites the config file.

On restart, the stored choice is used while the config's `active` is unchanged. If
you edit `active` in the config, the config is the newer word and the stored choice
is ignored. If `active.json` cannot be written, the switch still holds until restart
and the response says `"persisted": false`.

## Access control

Who may call Arke is not set in Arke's file. It is the stack-wide `auth_mode` in
`~/.config/subtexture/config.toml` (or the environment variable
`SUBTEXTURE_AUTH_MODE`):

```toml
auth_mode = "enforced"
```

- `permissive` (the default when the key or file is absent): no token is needed. A
  token that is sent but invalid is still refused with `401`.
- `enforced`: every route except `GET /arke/health`, `GET /health`,
  `GET /arke/whoami` and `GET /openapi.json` needs a valid Subtexture token as
  `Authorization: Bearer <token>`. A token issued to a service needs the scope
  `arke:use` in its grant, or the request is refused with `403`.
- `POST /servers/active` is an admin route. Enforced, it needs the token of the
  machine owner (the identity in `owner.json` in the identity directory); a service
  token is never enough. Permissive, no token is needed, but a token that is sent
  must be the owner's.

An unknown or unreadable `auth_mode` counts as `enforced`, and `/arke/health` then
reports it as `authModeError`. The mode is re-read about every two seconds, so
changing it needs no restart. Keys and grants are read from the Subtexture identity
directory (`SUBTEXTURE_IDENTITY_DIR`, else `<config dir>/identity`).

## Appendix: SaladCloud options

Both are optional and apply only to machines rented from SaladCloud.

### Salad group tags (optional)

For machines rented from SaladCloud that all join with the same tag set, Arke can ask
Salad which container group each machine belongs to and keep only that group's tag,
so `max_batch_by_tag` and `speed_rank` can tell classes apart:

```toml
[render_discovery.tailscale.salad_groups]
org = "example-org"
project = "example-project"
api_key_file = "salad-api-key"
refresh_seconds = 60

[render_discovery.tailscale.salad_groups.tags]
small-group = "tag:render-small"
```

The machine is matched by its hostname, which must have the form
`<prefix>-<machine_id>`.

### `[fleet_sampler]` (optional, Salad only)

```toml
[fleet_sampler]
enabled = true
org = "example-org"
project = "example-project"
api_key_file = "salad-api-key"
interval_seconds = 300
```

Appends rows to `<state>/arke/fleet-samples.csv` recording which Salad machines are
up. `scripts/fleet_report.py` combines that file and the log into cost per image.
Off by default.
