#!/usr/bin/env python3
"""Build the one kernel cell a Colab forge node runs: write setup.sh and its helpers onto
the VM, run setup.sh, then keep the cell running for as long as Forge does. Colab
reclaims a session whose kernel sits idle, even while a background process works.

usage: make_cell.py OUT.py
Reads FORGE_API_AUTH_FILE (required) and TS_AUTHKEY_FILE (optional; without it the node
does not join the tailnet) from the environment, and passes NODE_SUFFIX through when
set. The cell holds both secrets, so OUT.py is written readable by its owner only;
delete it once `colab exec` has read it.
"""
import base64, os, sys

here = os.path.dirname(os.path.abspath(__file__))
files = {f: base64.b64encode(open(os.path.join(here, f), "rb").read()).decode()
         for f in ("setup.sh", "fetch_models.py", "nginx.conf.template")}
env = {"FORGE_API_AUTH": open(os.path.expanduser(os.environ["FORGE_API_AUTH_FILE"])).read().strip()}
if os.environ.get("TS_AUTHKEY_FILE"):
    env["TS_AUTHKEY"] = open(os.path.expanduser(os.environ["TS_AUTHKEY_FILE"])).read().strip()
if os.environ.get("NODE_SUFFIX"):
    env["NODE_SUFFIX"] = os.environ["NODE_SUFFIX"]
src = f'''import base64, os, subprocess, time
os.makedirs("/content/forgenode-setup", exist_ok=True)
for f, b in {files!r}.items():
    open("/content/forgenode-setup/" + f, "wb").write(base64.b64decode(b))
e = dict(os.environ); e.update({env!r})
p = subprocess.Popen(["bash", "/content/forgenode-setup/setup.sh"], env=e, stdin=subprocess.DEVNULL,
                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
for line in p.stdout:
    print(line, end="", flush=True)
if p.wait() != 0:
    print("STOP: setup exited", p.returncode, flush=True)
else:
    n = 0
    while subprocess.run(["pgrep", "-f", "launch.py -f"], capture_output=True).returncode == 0:
        time.sleep(60); n += 1
        if n % 30 == 0:
            print("heartbeat:", n, "min, Forge alive", flush=True)
    print("STOP: Forge exited", flush=True)
'''
old = os.umask(0o077)
open(sys.argv[1], "w").write(src)
os.umask(old)
