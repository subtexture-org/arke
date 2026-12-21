# HTTP API

Arke serves HTTP on port 7407 by default. This page lists every route. Bodies are JSON
unless a route relays an upstream response, in which case the content type is the
upstream's.

## Conventions

- **Arke-originated errors** are JSON with `"origin": "arke"`, so a caller can tell
  them from an error the upstream server produced. Most also carry a `reason`.
- **Upstream answers are relayed unchanged.** Whenever an upstream server answers,
  its status code and body are passed through, including 4xx and 5xx. Arke makes up a
  status only when there is no upstream response at all.
- `scope` on a `503` says what it is about: `"fleet"` means try again shortly and
  nothing is wrong with the job; `"request"` means retrying the same job will not
  help.
- **Authentication** depends on the machine's `auth_mode` (see Configuration). In
  `enforced` mode every route except the open ones below needs
  `Authorization: Bearer <token>`.

| Class | Routes | Enforced mode | Permissive mode |
| --- | --- | --- | --- |
| open | `GET /arke/health`, `GET /health`, `GET /arke/whoami`, `GET /openapi.json` | no token | no token |
| admin | `POST /servers/active` | the machine owner's token; otherwise `403` | no token; a token that is sent must be the owner's |
| change | `POST /arke/controls/{id}` | the machine owner's token, or a service token whose grant from the machine owner holds `arke:admin`; otherwise `403` | no token; a token that is sent must be one of those two |
| read | `GET /arke/controls` | a valid token; a service token needs `arke:read`, `arke:use` or `arke:admin` | no token; a token that is sent must be valid |
| use | everything else | a valid token, with scope `arke:use` for a service token | no token; a token that is sent must be valid |

Refusals:

- `401`, `{"error": "...", "origin": "arke", "reason": "unauthorized"}` with a
  `WWW-Authenticate` header: no token in enforced mode, or a token that is present
  and not accepted (expired, wrong signature, and so on) in either mode.
- `403`, `{"reason": "forbidden"}`: a valid token that is not allowed. A service
  token without the scope also gets `"scope_required": "arke:use"`.

## Health and identity

### `GET /arke/health` and `GET /health`

Arke's state, from memory. Both return the same body. Open. Every field is described
in the install and run page. Always `200` while the process is serving.

### `GET /arke/whoami`

Open. Returns `{"identity", "caller", "actor", "service": "arke", "authMode"}`, plus
`username`, `squad`, `genesis`, `scope` and `expires` when a valid token is sent.
`caller` and `actor` are `null` without a token. A token that is sent and not
accepted returns `401` in either mode.

## Controls

The things a person can switch in Arke, as one list. A page or a command line can
show and change them without knowing Arke.

### `GET /arke/controls`

Read. `200` `{"service": "arke", "controls": [entry, ...]}`, in a stable order.

| Field | Meaning |
| --- | --- |
| `id` | Stable name, for example `render.active`. |
| `capability`, `group` | Which row and which section of a page the control belongs to. |
| `order` | Stable position in the list. |
| `label`, `help` | Fixed text. |
| `kind` | `toggle`, `select` or `action`. An action also has `actionLabel`. |
| `value` | What is in effect. |
| `target` | The value being moved to while `state` is `changing`; otherwise `null`. |
| `options` | For a select: `[{"value", "label"}]`. An option may carry `disabled` with a `reason`, `costs` and `confirm`. |
| `state`, `detail` | `ready`, `changing`, `failed` or `unavailable`, and why in plain words. |
| `retryAfterMs` | While changing: when to read the list again. |
| `canChange`, `cannotChangeReason` | Whether the caller who asked may change it, and why not. |
| `costs` | `{"amount", "currency", "per"}` for something rented; otherwise `null`. |
| `confirm` | A sentence to show before a disruptive change; otherwise `null`. |
| `needsRestart` | Whether a change waits for a restart. |
| `source` | `default`, `stack file`, `own file` or `control`. |
| `changedAt` | When a control last set it; otherwise `null`. |
| `version` | Send it back with a change. |

Arke's controls:

| `id` | Kind | What it switches |
| --- | --- | --- |
| `render.active` | select | The active render server. The same choice as `POST /servers/active`. |
| `server.<name>.pool` | toggle | Whether picture jobs may be sent to this render server, for each server under `[render_servers]`. The choice is kept in the state directory; `{"reset": true}` gives it back to `render_pool.enabled`. Taking the last server out carries a `confirm`, and picture requests are then refused until one is put back. |
| `machine.<name>.use` | select | Which server a machine runs, for each machine under `[machines]` in the config. The choices are its configured uses and `off`. |
| `group.<name>.run` | toggle | A rented group listed under `[rented_groups]`: on asks the provider to run it, off stops it. `costs` is its price per hour while it runs. |

A change to `group.<name>.run` asks the provider and answers with what the provider
then says. While machines are being found, or are still stopping, the entry is
`changing`, `detail` gives the counts, and `retryAfterMs` says when Arke will have
read the provider again. A group that was asked to run and has no machine yet stays
`changing` for as long as the provider takes. `{"reset": true}` is `422`
`no_default`: the state is the provider's, and there is no configured value. A
request the provider refuses is `502` `provider_refused`.

A change to `machine.<name>.use` answers `202`: Arke waits for the work in hand on the
machine, stops the server that runs, starts the one chosen, and waits until it
answers. Read the list again after `retryAfterMs`; `detail` says which step it is on.
The entry ends `ready`, or `failed` with the reason, for example that a job was still
running after the wait, in which case nothing was stopped. `value` is always what
answers on the machine, so a machine that was restarted shows `off`, and choosing its
use again starts it. A second change while one runs is `409` `busy`.

### `POST /arke/controls/{id}`

Change. Body: `{"value": <new value>, "version": "<version>"}`, or `{"reset": true}`
to go back to the configured value. `version` is optional; when sent, it must be the
one last read.

- `200` the updated entry. `202` the updated entry with `state: "changing"`.
- `404` `{"error": "unknown_control", "detail": "..."}`.
- `409` `{"error": "stale_version", "detail": "..."}`: the control changed since it
  was read. Read it again and retry.
- `409` `{"error": "busy" | "unavailable", "detail": "..."}`: a change to that control
  is under way, or its config is incomplete.
- `422` `{"error": "bad_body" | "bad_value" | "unknown_option", "detail": "..."}`.

A value set here is kept in Arke's state directory. The config file is never
rewritten.

The scope `arke:admin` is not part of the default grants. The machine owner adds it
to a service's grant on purpose, and it counts only in a grant from the machine
owner.

## Render servers

### `GET /servers`

```json
{"active": "gpu-box",
 "servers": {"gpu-box": "http://gpu-box.example:7860"},
 "pool": ["gpu-box"],
 "busy": {"gpu-box": false},
 "discovered": {"peers": {}, "age_s": null, "stale": true, "error": null}}
```

`servers` maps each addressable name (configured, plus discovered nodes that are
ready) to its URL. `pool` is the dispatch pool in configured order. `busy` says which
pool members hold a job at this moment. `discovered` is the tailnet discovery state.

### `POST /servers/active`

Admin. Body: `{"name": "<server>"}`. Makes that server the active one.

- `200` `{"active": "<name>", "url": "<url>", "persisted": true}`. `persisted` is
  `false` if the choice could not be written to `active.json`; it then holds until
  restart.
- `404` `{"error": "unknown server '<name>'", "servers": [...]}`: the name is not a
  known server.
- `422` `{"error": "expected {\"name\": \"<server>\"}"}`: the body is not JSON or has
  no `name`.

The config file is never rewritten.

### `GET|POST|PUT|DELETE /forge-neo/{path}`

The passthrough to a render server. Everything after `/forge-neo/` is the upstream
path, so `/forge-neo/sdapi/v1/txt2img` reaches the server's `/sdapi/v1/txt2img`.
Method, query string, request body, content type, response status and response body
are relayed unchanged.

Which server receives the request:

- `POST` to `sdapi/v1/txt2img` or `sdapi/v1/img2img`: a free server from the pool,
  chosen by `render_pool.order`. The server is held for the whole request, so it
  never runs two jobs from Arke at once. The call blocks until the render finishes;
  there is no timeout on POST.
- `POST` to `sdapi/v1/extra-single-image` (upscale): the active server, under its job
  lock.
- everything else, including all GETs: the active server, no lock. GETs time out
  after `timeouts.read_s` seconds (default 15); a timeout is reported as
  `backend_down` below.

Statuses Arke itself returns, all `503` with `"origin": "arke"`:

| `reason` | `scope` | When | Extra fields |
| --- | --- | --- | --- |
| `unconfigured` | `fleet` | No render server is configured, no active server is set for a request that needs one, or the pool is empty. The `error` text says which; `config` names the file to edit. | `config` |
| `busy` | `fleet` | Every eligible server holds a job. Retry shortly. | `busy`, `fleet` (`max_in_flight`, `current_in_flight`), `capacity_by_class` |
| `oversize` | `request` | `reshape` is off and the job asks for more images than any pool server's `max_batch`. Split the job. | `capacity_by_class` |
| `backend_down` | `fleet` | The chosen server gave no response at all (refused, unreachable, hung up, or a GET timed out). | none |

`capacity_by_class` maps each `max_batch` value (or `"unlimited"`) to
`{"free", "busy", "backends"}`. It is a reading at that moment, not a reservation.

Anything the render server itself returns, including its own `503`, is relayed as is.
To tell the two apart, look for `"origin": "arke"`.

## Generation servers

For kinds configured under `[gen.kinds]`. The routes forward requests unread and
unchanged to servers that queue their own work (for example ComfyUI). Arke does not
inspect or rewrite the request or the response.

### `GET /gen`

`{"kinds": {"<kind>": {"api", "forward", "available", "servers": {...}}}}`.
`available` is true when at least one server answered its last probe. Each server
entry has `url`, `up`, `running`, `pending` (queue lengths, or `null` when no
`queue_fields` are set), `error`, `info` (as configured), `checked_age_s`, and `from`
when the server came from a `tailscale` entry.

### `GET /gen/{kind}`

One kind's entry, in the shape above. `404` with a `kinds` list if the kind is not
configured.

### `GET|POST|PUT|DELETE /gen/{kind}/pick/{path}`

Arke picks the up server with the shortest queue (running plus pending; the first in
the table on a tie), forwards the request to `{server url}/{path}`, and names the
server in the response header `X-Arke-Server`. Use this for the first request of a
job, then send the rest of that job to `on/<that server>`.

### `GET|POST|PUT|DELETE /gen/{kind}/on/{server}/{path}`

Forwards to the named server. The name is the key in the kind's table: the
configured server name, or the tailnet hostname for `tailscale` entries.

For both forwarding routes, the upstream's status and body are returned, along with
these upstream headers when present: `Content-Type`, `Content-Disposition`,
`Cache-Control`, `Last-Modified` and `ETag`. Arke adds `X-Arke-Server`. The query
string is passed on. The longest one call may take is `gen.forward_timeout_s`
(default 300 seconds).

Statuses Arke itself returns, with `"origin": "arke"`:

| Status | Cause |
| --- | --- |
| `404` | Unknown kind (the body lists `kinds`); unknown server for `on` (the body lists the kind's `servers`); or a kind with `forward = false`, in which case the body names `send_to`. |
| `503`, `reason: "backend_down"`, `scope: "fleet"` | For `pick`, no server of the kind answered its last probe. For `on`, the named server gave no response. The body lists the kind's `servers`. After a failed forward the server shows as down until the next probe. |

## Other

`GET /openapi.json` returns the generated API description and is open. The
interactive `/docs` and `/redoc` pages are disabled.
