"""The ``panescope`` command (P32, P33): ``version``, ``init``, ``serve``, ``doctor``,
``service``, ``cert``, ``code install`` (VS Code from Microsoft), ``decide`` (the decision page), ``memory-helper`` (the root commands of the
memory helper), ``hub`` (invite, list and remove the machines of a hub), ``join`` and ``leave`` (this
instance as a member of a hub).

argparse only (no new dependency). Each subcommand lives in its own module and is
imported when it runs, so ``panescope version`` never reads the config.
"""
from __future__ import annotations

import argparse
import sys

from panescope import __version__


def _port(v: str) -> int:
    try:
        p = int(v)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{v!r} is not an integer") from None
    if not 1 <= p <= 65535:
        raise argparse.ArgumentTypeError(f"{p} is not in 1..65535")
    return p


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="panescope", description="A private web cockpit for one workstation.",
        epilog="Config: $PANESCOPE_CONFIG or ~/.config/panescope/panescope.toml.")
    sub = ap.add_subparsers(dest="cmd", metavar="COMMAND", required=True)
    sub.add_parser("version", help="print the version")
    p = sub.add_parser("init", help="write panescope.toml (mode standalone), the CA and the server certificate")
    p.add_argument("--force", action="store_true", help="replace existing files (keeps a .bak)")
    p.add_argument("--address", metavar="ADDR",
                   help="the address the browser will open (an IP, a host name or an https:// URL, optionally "
                        "with :port): writes bind, port and origin for it and a server certificate naming it")
    p = sub.add_parser("serve", help="run the panel (standalone: TLS + client certificates; proxy: loopback only)")
    p.add_argument("--port", type=_port, help="override [server] port (never the host)")
    p = sub.add_parser("doctor", help="check the config, the auth mode's files and the optional dependencies")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p = sub.add_parser("service", help="install, remove or show the systemd user unit (panescope.service)")
    p.add_argument("action", choices=("install", "uninstall", "status"))
    from ..config import ca_dir  # the environment only; the toml is not read
    p = sub.add_parser("cert", help=f"device client certificates from a local CA in {str(ca_dir()).replace('%', '%%')}")
    cs = p.add_subparsers(dest="action", metavar="ACTION", required=True)
    cs.add_parser("init", help="create the CA (refuses if one exists)")
    c = cs.add_parser("new", help="a new device key + certificate + .p12 (password printed once)")
    c.add_argument("device", help="device name, [a-z0-9][a-z0-9-]{0,39}")
    c.add_argument("--days", type=int, default=730, help="validity in days (default 730, at most 1100)")
    c.add_argument("--scope", choices=("decisions",), default=None,
                   help="decisions: the certificate reaches the decision routes only (OU=decisions)")
    c = cs.add_parser("server", help="the TLS server certificate for standalone mode (from the CA)")
    c.add_argument("--name", action="append", metavar="N",
                   help="an extra DNS name or IP address (repeatable); hostname, localhost, "
                        "127.0.0.1 and ::1 are always included")
    c.add_argument("--days", type=int, default=397, help="validity in days (default 397, at most 825)")
    cs.add_parser("list", help="every certificate issued: serial, status, expiry, name")
    c = cs.add_parser("revoke", help="revoke every certificate of a device, or one serial; new CRL")
    c.add_argument("key", metavar="DEVICE|SERIAL")
    cs.add_parser("crl", help="regenerate the CRL")
    cs.add_parser("ca-cert", help="print the CA certificate (public)")
    p = sub.add_parser("code", help="VS Code in the browser: install Microsoft's VS Code CLI and its user unit")
    cs = p.add_subparsers(dest="action", metavar="ACTION", required=True)
    c = cs.add_parser("install", help="download the VS Code CLI from Microsoft's update service (asks you to accept "
                                      "Microsoft's licence), link it as current, write panescope-code.service")
    c.add_argument("--force", action="store_true",
                   help="replace a unit and a current link that panescope did not write (never a symlinked unit)")
    p = sub.add_parser("memory-helper", help="print the root commands that install the memory helper "
                                             "(clear the RAM cache)")
    p.add_argument("--remove", action="store_true", help="print the commands that remove it instead")
    from . import decide  # its options only; the config is read when it runs
    decide.add_arguments(sub.add_parser("decide", help="post questions to the decision page and read the answers"))
    from . import hub  # its options only
    hub.add_arguments(sub.add_parser("hub", help="this instance as a hub: invite, list and remove machines"))
    p = sub.add_parser("join", help="make this machine a member of a hub, with the invite the hub printed")
    p.add_argument("invite", help="the invite (one line, from `panescope hub invite NAME` on the hub)")
    sub.add_parser("leave", help="stop being a member of the hub: delete this machine's link keys")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    if args.cmd == "version":
        print(__version__)
        return 0
    if args.cmd == "init":
        from . import init
        return init.run(force=args.force, address=args.address)
    if args.cmd == "serve":
        from . import serve
        return serve.run(port=args.port)
    if args.cmd == "cert":
        from . import cert
        return cert.run(args)
    if args.cmd == "code":
        from ..code import install
        return install.run(force=args.force)
    if args.cmd == "decide":
        from . import decide
        return decide.run(args)
    if args.cmd == "hub":
        from . import hub
        return hub.run(args)
    if args.cmd in ("join", "leave"):
        from . import member
        return member.run_join(args.invite) if args.cmd == "join" else member.run_leave()
    if args.cmd == "memory-helper":
        from . import memory
        return memory.run(remove=args.remove)
    if args.cmd == "service":
        from . import service
        return {"install": service.install, "uninstall": service.uninstall,
                "status": service.status}[args.action]()
    from . import doctor
    return doctor.run(as_json=args.json)
