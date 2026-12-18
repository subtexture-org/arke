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
