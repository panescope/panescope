"""``panescope hub invite NAME | list | remove NAME``: the machines of this hub.

They work on the hub's state folder (``<state>/hub``, ``hub/store.py``) whether the server runs or
not; the running server sees every change at once (it reads the list again when it changed) and
closes a removed machine's link within a second.
"""
from __future__ import annotations

import datetime as dt
import sys

from .. import config


def add_arguments(p) -> None:
    hs = p.add_subparsers(dest="action", metavar="ACTION", required=True)
    c = hs.add_parser("invite", help="a one-time invite for a new machine (valid 15 minutes, usable once)")
    c.add_argument("name", help="the machine's name, [a-z0-9][a-z0-9-]{0,39}")
    hs.add_parser("list", help="the machines of this hub and the open invites")
    c = hs.add_parser("remove", help="remove a machine: its key is deleted and its link closed")
    c.add_argument("name")


def _when(t: int | None) -> str:
    if t is None:
        return "never"
    return dt.datetime.fromtimestamp(t).astimezone().strftime("%Y-%m-%d %H:%M")


def run(args, out=None, err=None) -> int:
    from ..hub import server, store as st
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        config.validate_all()
        hub = server.store_from_config()
        if args.action == "invite":
            text, expires = server.new_invite(hub, args.name)
            if not server.enabled():
                print("note: [hub] enabled is not set in panescope.toml; the invite works once it is set "
                      "and the server restarted", file=err)
            print(f"Invite for {args.name} (valid until {_when(expires)}, usable once). On that machine run:\n",
                  file=out)
            print(f"    panescope join {text}\n", file=out)
            return 0
        if args.action == "list":
            ms = hub.machines()
            invites = hub.invites()
            if not ms and not invites:
                print("no machines", file=out)
                return 0
            for m in ms:
                print(f"{m.name:<40}  added {_when(m.added)}  last seen {_when(m.last_seen)}  "
                      f"version {m.version or '?'}", file=out)
            for i in invites:
                print(f"{i['name']:<40}  invited, open until {_when(i['expires'])}", file=out)
            return 0
        invited = any(i["name"] == args.name for i in hub.invites())
        if hub.remove(args.name):
            print(f"removed {args.name}: its key is deleted; a running hub closes its link within a second",
                  file=out)
            return 0
        if invited:
            print(f"cancelled the open invite for {args.name}", file=out)
            return 0
        print(f"panescope hub remove: no machine named {args.name!r}", file=err)
        return 1
    except (st.NameRefused, st.StoreError, config.ConfigError, ValueError, OSError) as e:
        print(f"panescope hub {args.action}: {e}", file=err)
        return 1
