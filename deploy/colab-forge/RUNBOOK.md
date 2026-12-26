# Colab forge node

Runs Forge (forge-neo) with stock Krea 2 Turbo on a Google Colab GPU and joins it to your
tailnet as a render server. Arke finds it the way it finds the Salad forge nodes: by the
tailnet tag `tag:forge`, on port 8000, with the credential in
`render_discovery.tailscale.api_auth_file`. No change to Arke's config is needed.

Arke hands a render to the first free server in its pool, so the node takes work only
when the servers ahead of it are busy. For it to get any, the caller must send more
than one render at a time: in Horae that is `image_workers`. Set it to the most servers
you expect at once. A worker with no free server gets Arke's 503 busy, which Horae treats
as a bounce: the item goes back in line with no attempt used, and the worker asks again.

## What you need

- The `colab` CLI, signed in (`colab --auth=adc usage` prints your balance).
- A Tailscale OAuth client with the Auth Keys scope (write) and the tag `tag:forge`,
  its secret (`tskey-client-...`) in a file. The node joins as an ephemeral,
  preauthorized machine and leaves the tailnet by itself when the VM is gone. An OAuth
  secret does not expire, unlike an auth key.
- The Forge credential Arke sends to discovered nodes (`user:pass`), in a file.
- Arke running, and horaed reporting queued pictures (`GET $HORAE/horae/health`, field
  `images.queued`).

## Files

| File | Runs on | Does |
|---|---|---|
| `supervise.sh` | your machine | Waits for queued pictures, asks Colab for a card until one is free, starts the node, stops it after `IDLE_MIN` minutes with nothing queued, repeats |
| `make_cell.py` | your machine | Builds the one kernel cell that carries the files below and the two secrets to the VM |
| `setup.sh` | the VM | Installs Forge, downloads and checks the models, joins the tailnet, starts nginx and Forge |
| `fetch_models.py` | the VM | Downloads model files from Hugging Face in parallel ranges |
| `nginx.conf.template` | the VM | The allowlisting front on port 8000, the same one the Salad forge image uses |

## Run it

```bash
FORGE_API_AUTH_FILE=~/path/to/forge-node-auth TS_AUTHKEY_FILE=~/path/to/ts-oauth-forge \
  nohup bash deploy/colab-forge/supervise.sh >> ~/.local/state/arke/colab-forge/supervise.log 2>&1 &
```

Settings (environment variables, all optional):

| Variable | Default | Meaning |
|---|---|---|
| `CARDS` | `G4;H100;A100 --high-mem;A100;L4` | Cards to ask for, in order, separated by `;` |
| `SLOT` | unset | A number, to run several supervisors at once: sessions and the node's tailnet name end in `-s<SLOT>`, and each supervisor watches only its own node |
| `RETRY_S` | `120` | Seconds between rounds of asking when no card is free |
| `IDLE_MIN` | `20` | Minutes with no pictures queued before the card is stopped |
| `HORAE` | `http://127.0.0.1:7405` | Where to read the count of queued pictures |
| `ARKE` | `http://127.0.0.1:7407` | Where to check that the node is in the pool |
| `STATE` | `~/.local/state/arke/colab-forge` | Logs of each session's setup cell |

Stop everything: kill `supervise.sh` first, then `colab --auth=adc stop -s <session>` for
each line of `colab --auth=adc ls`. A card costs compute units for as long as its session
exists.

## Things Colab does that you have to work around

- `colab ssh` is refused (HTTP 403) on GPU runtimes. Everything runs through `colab exec`
  as a kernel cell.
- Colab ends a session whose kernel is idle, even while a background process is using the
  GPU. The cell built by `make_cell.py` stays running for as long as Forge does.
- The kernel environment sets `UV_SYSTEM_PYTHON` and `PYTHONPATH`. `setup.sh` unsets both
  so the node's venv is its own.
- A request for a card type that is full fails at once with HTTP 503; the supervisor
  keeps asking.
- Colab may not allow a kernel network device, and then the tailnet runs in userspace
  mode, where transfers between your machine and the VM can be slow. A render's request
  is small; its answer carries the finished pictures.
