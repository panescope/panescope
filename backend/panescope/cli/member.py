"""``panescope join INVITE`` and ``panescope leave``: this instance as a member of a hub.

``join`` stores the keys in ``<state>/member`` (``member/state.py``); the link runs while ``[member]
hub`` in panescope.toml names that hub (a running panel starts it within a second). ``leave`` deletes
the keys; a running panel closes its link within a second. The hub keeps listing the machine until
it is removed there (``panescope hub remove NAME``).
"""
from __future__ import annotations

import sys

from .. import config


def run_join(text: str, out=None, err=None) -> int:
    from ..hub.store import StoreError
    from ..member import join as mj, store_from_config
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        config.validate_all()
        res = mj.join(text, store_from_config())
    except (mj.JoinError, StoreError, config.ConfigError, OSError) as e:
        print(f"panescope join: {e}", file=err)
        return 1
    j = res.joined
    print(f"Joined the hub {j.hub} as {j.name}.", file=out)
    if not res.same_minor:
        print(f"note: the hub runs version {res.hub_version} and this machine a different minor version; the "
              "hub shows it as needing an update and passes nothing through until both match", file=err)
    if config.value("member.hub") == j.hub:
        print("The panel links to the hub within a second if it is running (else when it starts).", file=out)
    else:
        print("To link, put this in panescope.toml and restart the panel:\n", file=out)
        print(f'    [member]\n    hub = "{j.hub}"\n', file=out)
        if config.value("member.hub"):
            print(f"note: [member] hub names {config.value('member.hub')} now; no link runs until it names "
                  f"{j.hub}", file=err)
    return 0


def run_leave(out=None, err=None) -> int:
    from ..hub.store import StoreError
    from ..member import join as mj, store_from_config
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        config.validate_all()
        had, current = mj.leave(store_from_config())
    except (StoreError, config.ConfigError, OSError) as e:
        print(f"panescope leave: {e}", file=err)
        return 1
    if not had:
        print("panescope leave: this machine is not a member of any hub", file=err)
        return 1
    where = f"the hub {current.hub}" if current else "its hub"
    print(f"Left {where}: the keys are deleted; a running panel closes its link within a second.", file=out)
    if current:
        print(f"The hub still lists this machine as {current.name} until it is removed there: "
              f"panescope hub remove {current.name}", file=out)
    if config.value("member.hub"):
        print("You may remove the [member] section from panescope.toml.", file=out)
    return 0
