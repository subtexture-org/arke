# Install and run

## Install

Arke needs Python 3.13 or newer. From a checkout of the repository:

```
uv sync
```

This creates `.venv/` and installs the `arke` command into it. Run it as
`.venv/bin/arke`, or as `uv run arke`. Its dependencies are `fastapi`, `uvicorn`,
`pyyaml` and `cryptography`. Upstream calls use the standard library.

Check the install:

```
.venv/bin/arke --version
```

## The `arke` command

```
arke daemon run                  serve in the foreground
arke daemon start [--timeout S]  start detached; return once health answers
arke daemon stop [--timeout S]   end the running Arke and wait for it to exit
arke daemon restart [--timeout S]  stop, then start
arke daemon status [--json]      report on the running Arke
arke controls [--json]           what can be switched, and how each stands
arke set <id> <value>            change one control
arke set <id> --default          put one control back to its configured value
arke config show [--json]        the config in effect and which file set what
arke config check [--json]       problems in the config; exit 1 on an error
```

Short forms: `arke run`, `arke start`, `arke stop`, `arke restart` and `arke status`
are the same as the `daemon` actions of those names. `arke start` runs Arke in the
background and returns when health answers, as `iris start` does; `arke run` stays
in the terminal.

`controls` and `set` talk to the running Arke; see "Controls" in the HTTP API. They
send the token given with `--token` or in `SUBTEXTURE_TOKEN`. With neither, they ask
`git lex identity token --owner` for the machine owner's token, so the person who
owns the machine types `arke set <id> <value>` and nothing else. git-lex refuses that
inside an agent's session; a read then uses the session's own token, and a change is
refused. In enforced mode `set` needs the machine owner's token.

- **run** serves until it is signalled. If another Arke is already running it
  prints the pid and exits with status 1. When stderr is a terminal, output goes to
  the terminal and the log file; when detached it goes to the log file only.
- **start** launches `run` in a new session with output appended to the log, then
  polls the health route. It returns 0 once health answers, and 1 if the process
  exits first or health does not answer within the timeout (default 60 seconds). On
  failure it prints the last lines of the log.
- **stop** sends SIGTERM and waits for the process to exit. The listener closes at
  once, but the process stays alive until in-flight renders finish. After the
  timeout (default 150 seconds) it sends SIGKILL. It exits 0 if nothing was running.
  It will not signal a pid in the pid file that is not an Arke process.
- **restart** is `stop`, then `start`, with default timeouts.
- **status** reads `/arke/health` (falling back to `/health`) and prints a short
  summary: version, pid, uptime, auth mode, config file, active server, each render
  server and whether it is answering, each generation kind, and the last two hours'
  counts. With `--json` it prints the health body unchanged, or
  `{"ok": false, "service": "arke", "running": false}` when nothing answers. Exit
  status is 0 when running and 3 when not.

`status` looks for Arke at the configured bind address and port (a bind of
`0.0.0.0` or `::` is queried as `127.0.0.1`).

## Files and logs

Arke follows the Subtexture directory layout. The state directory is
`$SUBTEXTURE_STATE_DIR`, else `$XDG_STATE_HOME/subtexture`, else
`~/.local/state/subtexture`. The config directory is `$SUBTEXTURE_CONFIG_DIR`, else
`$XDG_CONFIG_HOME/subtexture`, else `~/.config/subtexture`.

| Path | Contents |
| --- | --- |
| `<state>/run/arke.pid` | pid of the running Arke, removed on exit |
| `<state>/logs/arke.log` | log, appended to |
| `<state>/logs/arke.log.1` | the one rotated log file |
| `<state>/arke/active.json` | the active-server choice made at run time |
| `<state>/arke/machines.json` | which use each machine under `[machines]` was last put on |
| `<state>/arke/fleet-samples.csv` | fleet sampler output, if enabled |

The log is capped at 50 MB. When it reaches the cap it is renamed to `arke.log.1`
(replacing any earlier one) and a new `arke.log` is begun, so at most about 100 MB
is kept. Each forwarded request writes one `arke-req` line with the method, upstream
path, server name, outcome, elapsed time and upstream URL. Render requests also log
image count, batch size, steps and pixel size.

## Health: `GET /arke/health`

Health is answered from memory. Arke makes no request to any other machine when
you call it, so polling it does not create traffic. What it says about upstream
servers was learned by background probes and by the calls Arke forwarded.
`/health` returns the same body. Neither route needs a token, in either auth mode.

| Field | Meaning |
| --- | --- |
| `ok` | always `true`: this process is serving. Whether a render server answers is `anyReachable`. |
| `service`, `version` | `"arke"` and the package version |
| `port`, `pid`, `startedAt`, `uptimeSeconds` | the process |
| `authMode` | `"permissive"` or `"enforced"` |
| `authModeError` | present only when the auth setting could not be read; Arke then acts as enforced |
| `configFile` | the user config file in use, or `null` when only packaged defaults apply |
| `configuredCapabilities` | `"forge"` when any render server or discovery is configured, followed by the names of the `gen` kinds |
| `active`, `active_url` | the active render server |
| `servers` | names of every addressable render server (static and discovered, ready) |
| `pool`, `busy` | the pool's members, and for each whether it holds a job now |
| `discovered` | what tailnet discovery currently sees: `peers`, `age_s`, `stale`, `error` |
| `renderServers` | one row per known render server: `name`, `url`, `reachable`, `lastAnswerAt`, `lastStatus`, `lastErrorAt`, `lastError` |
| `anyReachable` | `true` if any row in `renderServers` is reachable |
| `gen` | per generation kind: `available`, `forward`, `servers`, `up` |
| `upstreamLastAnswer` | map keyed `forge/<name>` and `<kind>/<name>`; each value is `{status: "up", asOf, httpStatus}`, `{status: "down", asOf, error}` or `{status: "unknown", asOf: null}` |
| `lastUpstreamAnswerAt` | when any upstream last answered with a status below 500 |
| `last2h` | counts for the last two hours, see below |

`reachable` is `null` until Arke has any evidence about a server, then whether the
most recent evidence was an answer. Any HTTP status counts as an answer, including
an error status; no response at all counts as an error. Static render servers are
probed with one GET to `health.probe_path` every `health.probe_seconds` (default 10
seconds, path `/internal/ping`). Discovered nodes and generation servers are not
probed by this poller; their own threads report in.

`last2h` covers 24 buckets of 5 minutes:

- `processed`, `failed`: calls the upstream answered, and calls it did not answer or
  answered with status 500 or above. A call is counted in one or the other, never both;
- `meanMs`, `p95Ms`, `maxMs`: timings over all of those calls;
- `byKind`: the same per kind, where `/forge-neo` calls count as `forge` and
  `/gen/<kind>` calls count under the kind;
- `bucketSeconds`, `bucketStartEpoch`, `processedBuckets`, `failedBuckets`: the
  per-bucket series, oldest first.

One event is counted for each non-GET call Arke forwards. A call is failed if the
upstream did not answer or answered 5xx. A `503` that Arke itself returns (busy,
oversize, unconfigured) forwarded nothing and is not counted.

## Who is calling: `GET /arke/whoami`

Returns who Arke takes the caller to be from the bearer token:

```json
{"identity": "subtexture", "caller": null, "actor": null, "service": "arke", "authMode": "permissive"}
```

With no `Authorization` header `caller` and `actor` are `null`. With a valid token
the body also carries `username`, `squad`, `genesis`, `scope` and `expires`. A token
that is sent and not accepted returns `401` in either mode. This route needs no
token.

## Legacy `GET /health`

`/health` is the older name for `/arke/health` and returns the identical body. Use
`/arke/health` in new code. `arke daemon status` tries `/arke/health` first.
