"""arke.cli — the `arke` command.

    arke daemon run                 serve in the foreground
    arke daemon start               start detached; returns once health answers
    arke daemon stop                end the running Arke and wait for it to exit
    arke daemon restart             stop, then start
    arke daemon status [--json]     exit status 0 when running, 3 when not

`arke start`, `arke stop` and `arke status` are short forms of `daemon run`,
`daemon stop` and `daemon status`.
"""
from __future__ import annotations

import argparse
import sys

from . import __version__


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="arke",
        description="Arke, a render gateway: one address in front of your image and "
                    "video generation servers.")
    p.add_argument("--version", action="version", version=f"arke {__version__}")
    sub = p.add_subparsers(dest="command", metavar="<command>")

    def add_status(parent, name, **kw):
        s = parent.add_parser(name, **kw)
        s.add_argument("--json", action="store_true", help="print the health body as JSON")
        s.set_defaults(action="status")

    def add_stop(parent, name, **kw):
        s = parent.add_parser(name, **kw)
        s.add_argument("--timeout", type=float, default=None, metavar="SECONDS",
                       help="how long to wait for in-flight renders before killing (default 150)")
        s.set_defaults(action="stop")

    def add_start(parent, name, **kw):
        s = parent.add_parser(name, **kw)
        s.add_argument("--timeout", type=float, default=None, metavar="SECONDS",
                       help="how long to wait for health to answer (default 60)")
        s.set_defaults(action="start")

    daemon = sub.add_parser("daemon", help="run, start, stop, restart or inspect the service")
    dsub = daemon.add_subparsers(dest="daemon_command", metavar="<action>", required=True)
    dsub.add_parser("run", help="serve in the foreground").set_defaults(action="run")
    add_start(dsub, "start", help="start detached and wait until health answers")
    add_stop(dsub, "stop", help="end the running Arke and wait for it to exit")
    r = dsub.add_parser("restart", help="stop, then start")
    r.add_argument("--timeout", type=float, default=None, metavar="SECONDS",
                   help="how long to wait for the stop, and again for the start")
    r.set_defaults(action="restart")
    add_status(dsub, "status", help="report on the running Arke (exit 0 running, 3 not)")

    sub.add_parser("start", help="same as `daemon run`").set_defaults(action="run")
    add_stop(sub, "stop", help="same as `daemon stop`")
    add_status(sub, "status", help="same as `daemon status`")
    return p


def main(argv: list[str] | None = None) -> None:
    parser = _parser()
    args = parser.parse_args(argv)
    action = getattr(args, "action", None)
    if action is None:
        parser.print_help(sys.stderr)
        raise SystemExit(2)
    from . import daemon
    if action == "run":
        code = daemon.run()
    elif action == "start":
        code = daemon.start(args.timeout or daemon.START_WAIT_S)
    elif action == "stop":
        code = daemon.stop(args.timeout or daemon.DRAIN_S)
    elif action == "restart":
        code = (daemon.stop(args.timeout or daemon.DRAIN_S)
                or daemon.start(args.timeout or daemon.START_WAIT_S))
    else:
        code = daemon.status(as_json=args.json)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
