"""arke.cli — the `arke` command.

    arke daemon run                 serve in the foreground
    arke daemon start               start detached; returns once health answers
    arke daemon stop                end the running Arke and wait for it to exit
    arke daemon restart             stop, then start
    arke daemon status [--json]     exit status 0 when running, 3 when not

    arke controls [--json]          what can be switched, and how each stands
    arke set <id> <value>           change one control
    arke set <id> --default         put one control back to its configured value
    arke config show [--json]       the config in effect and which file set what
    arke config check [--json]      problems in the config (exit 1 on an error)

`arke run`, `arke start`, `arke stop`, `arke restart` and `arke status` are short
forms of the same `daemon` actions. `start` detaches; `run` stays in the terminal.

`controls` and `set` talk to the running Arke. They send the token in --token or
$SUBTEXTURE_TOKEN; with neither they ask `git lex identity token --owner`. On an
enforced machine `set` needs the machine owner's token.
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

    sub.add_parser("run", help="same as `daemon run`").set_defaults(action="run")
    add_start(sub, "start", help="same as `daemon start`")
    rs = sub.add_parser("restart", help="same as `daemon restart`")
    rs.add_argument("--timeout", type=float, default=None, metavar="SECONDS",
                    help="how long to wait for the stop, and again for the start")
    rs.set_defaults(action="restart")
    add_stop(sub, "stop", help="same as `daemon stop`")
    add_status(sub, "status", help="same as `daemon status`")

    def add_token(s):
        s.add_argument("--token", default=None, metavar="TOKEN",
                       help="the caller's token (default: $SUBTEXTURE_TOKEN, then the "
                            "machine owner's from `git lex identity token --owner`)")

    cf = sub.add_parser("config", help="show the config in effect, or check it")
    cfsub = cf.add_subparsers(dest="config_command", metavar="<action>", required=True)
    for word, text in (("show", "the values in effect and which file set them"),
                       ("check", "problems in the config; exit 1 on an error")):
        one = cfsub.add_parser(word, help=text)
        one.add_argument("--json", action="store_true")
        one.set_defaults(action=f"config-{word}")

    c = sub.add_parser("controls", help="list what can be switched, and how each stands")
    c.add_argument("--json", action="store_true", help="print the list as JSON")
    add_token(c)
    c.set_defaults(action="controls")
    st = sub.add_parser("set", help="change one control")
    st.add_argument("id", help="the control, as `arke controls` names it")
    st.add_argument("value", nargs="?", default=None, help="the new value")
    st.add_argument("--default", action="store_true", dest="reset",
                    help="put the control back to its configured value")
    add_token(st)
    st.set_defaults(action="set")
    return p


def main(argv: list[str] | None = None) -> None:
    parser = _parser()
    args = parser.parse_args(argv)
    action = getattr(args, "action", None)
    if action is None:
        parser.print_help(sys.stderr)
        raise SystemExit(2)
    if action in ("config-show", "config-check"):
        from . import configcheck
        fn = configcheck.show_command if action == "config-show" else configcheck.check_command
        raise SystemExit(fn(args.json))
    from . import daemon
    if action == "run":
        code = daemon.run()
    elif action == "start":
        code = daemon.start(args.timeout or daemon.START_WAIT_S)
    elif action == "stop":
        code = daemon.stop(args.timeout or daemon.DRAIN_S)
    elif action == "controls":
        code = daemon.controls(as_json=args.json, token=args.token)
    elif action == "set":
        if args.reset == (args.value is not None):
            parser.error("give a value, or --default, and not both")
        code = daemon.set_control(args.id, args.value, reset=args.reset, token=args.token)
    elif action == "restart":
        code = (daemon.stop(args.timeout or daemon.DRAIN_S)
                or daemon.start(args.timeout or daemon.START_WAIT_S))
    else:
        code = daemon.status(as_json=args.json)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
