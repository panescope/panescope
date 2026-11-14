"""``panescope service install | uninstall | status`` (P32): a systemd *user* unit that runs
``panescope serve``.

The only file this module reads or writes is ``${XDG_CONFIG_HOME:-~/.config}/systemd/user/
panescope.service``, and every ``systemctl`` call names ``panescope.service``. A unit is ours
only when its first line is ``MARKER``: install refuses to replace, and uninstall refuses to
remove, a unit without it (a symlink counts as foreign). Other units are never
opened.

``inspect()`` is shared with ``panescope doctor`` (its ``unit`` and ``linger`` checks).
"""
from __future__ import annotations

import os
import pwd
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from .. import config

UNIT = "panescope.service"
MARKER = "# Written by `panescope service install`; `panescope service uninstall` removes it."
TIMEOUT = 15.0

TEMPLATE = """{marker}
[Unit]
Description=Panescope: private web cockpit
After=network-online.target
Wants=network-online.target
# A config that refuses to start stops after 5 tries instead of looping forever.
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
WorkingDirectory=%h
Environment=PYTHONUNBUFFERED=1
{env}ExecStart={exec_start}
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
"""


class ServiceError(RuntimeError):
    pass


# --- paths and unit text ------------------------------------------------------------------

def unit_dir() -> Path:
    x = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(x) if x and os.path.isabs(x) else Path.home() / ".config"
    return base / "systemd" / "user"


def unit_path() -> Path:
    return unit_dir() / UNIT


def exec_argv() -> list[str]:
    """How the unit runs us: the absolute path of the running ``panescope`` script (not
    resolved: a pipx symlink in ~/.local/bin stays valid across upgrades), else this
    interpreter with ``-m panescope.cli``."""
    a0 = sys.argv[0] if sys.argv else ""
    if Path(a0).name == "panescope" and os.path.isfile(a0) and os.access(a0, os.X_OK):
        return [os.path.abspath(a0)]
    return [os.path.abspath(sys.executable), "-m", "panescope.cli"]


def _sd_arg(s: str) -> str:
    """One word for a unit file: ``%`` → ``%%``, ``$`` → ``$$``; quoted when needed."""
    if any(c in s for c in "\n\r\0"):
        raise ServiceError(f"{s!r}: a newline or NUL cannot go into a unit file")
    out = s.replace("%", "%%").replace("$", "$$")
    if any(c.isspace() or c in "\"'\\;" for c in out):
        out = '"' + out.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return out


def render_unit(argv: list[str] | None = None) -> str:
    path, explicit = config.config_path()
    env = f"Environment={_sd_arg('PANESCOPE_CONFIG=' + str(path.absolute()))}\n" if explicit else ""
    exec_start = " ".join(_sd_arg(a) for a in [*(argv or exec_argv()), "serve"])
    return TEMPLATE.format(marker=MARKER, env=env, exec_start=exec_start)


def _read_unit() -> str | None:
    """``None`` when absent; the text when a regular file; ``ServiceError`` otherwise."""
    p = unit_path()
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise ServiceError(f"{p} is not a regular file (a symlink?); not touching it")
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, encoding="utf-8", errors="replace") as f:
        return f.read()


def is_ours(text: str) -> bool:
    return text.split("\n", 1)[0].rstrip("\r") == MARKER


# --- systemctl / loginctl -----------------------------------------------------------------

def _run(tool: str, *args: str) -> subprocess.CompletedProcess | None:
    exe = shutil.which(tool)
    if exe is None:
        return None
    try:
        return subprocess.run([exe, *args], capture_output=True, text=True, timeout=TIMEOUT,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    r = _run("systemctl", "--user", *args)
    if r is None:
        raise ServiceError("systemctl --user is not available (no systemd user manager?)")
    if check and r.returncode != 0:
        msg = (r.stderr or r.stdout).strip() or f"exit {r.returncode}"
        raise ServiceError(f"systemctl --user {' '.join(args)}: {msg}")
    return r


def _user() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get("USER", "") or str(os.getuid())


def linger() -> bool | None:
    """True / False, or None when loginctl cannot say."""
    r = _run("loginctl", "show-user", _user(), "--property=Linger", "--value")
    if r is None or r.returncode != 0:
        return None
    v = r.stdout.strip()
    return True if v == "yes" else False if v == "no" else None


def linger_cmd() -> str:
    return f"sudo loginctl enable-linger {_user()}"


def inspect() -> dict:
    """``{"path", "unit": "absent"|"ours"|"foreign", "detail"?, "systemd": bool,
    "enabled": str, "active": str, "linger": bool|None}``. Never raises."""
    out: dict = {"path": str(unit_path()), "unit": "absent", "systemd": shutil.which("systemctl") is not None,
                 "enabled": "", "active": "", "linger": linger()}
    try:
        text = _read_unit()
    except (ServiceError, OSError) as e:
        out.update(unit="foreign", detail=str(e))
        text = None
    else:
        if text is not None:
            out["unit"] = "ours" if is_ours(text) else "foreign"
    if out["systemd"] and out["unit"] != "absent":
        for key, verb in (("enabled", "is-enabled"), ("active", "is-active")):
            r = _run("systemctl", "--user", verb, UNIT)
            out[key] = (r.stdout.strip().splitlines() or ["unknown"])[0] if r is not None else "unknown"
    return out


# --- commands -----------------------------------------------------------------------------

def _write_unit(text: str) -> None:
    d = unit_dir()
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".{UNIT}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, unit_path())
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def install() -> int:
    from . import serve
    from .. import tlsctx
    try:
        serve.prepare()  # what `serve` checks before binding: config, mode, bind; TLS files in standalone
    except (config.ConfigError, serve.BindRefused, tlsctx.TLSConfigError, ValueError) as e:
        print(f"panescope service install: the panel cannot start: {e}\n"
              "Fix it first (`panescope init`, `panescope doctor`).", file=sys.stderr)
        return 1
    try:
        old = _read_unit()
        if old is not None and not is_ours(old):
            raise ServiceError(f"{unit_path()} exists and was not written by panescope "
                               "(no marker line); not replacing it")
        if shutil.which("systemctl") is None:
            raise ServiceError("systemctl is not on PATH (no systemd?); run `panescope serve` yourself")
        _write_unit(render_unit())
        _systemctl("daemon-reload")
        if old is None:
            _systemctl("enable", "--now", UNIT)
        else:
            _systemctl("enable", UNIT)
            _systemctl("restart", UNIT)
    except (ServiceError, OSError) as e:
        print(f"panescope service install: {e}", file=sys.stderr)
        return 1
    print(f"{'Updated' if old is not None else 'Installed'} {unit_path()} and started {UNIT}.")
    lg = linger()
    if lg is not True:
        why = "is off" if lg is False else "could not be checked"
        print(f"Linger {why}: the panel stops when you log out. To keep it running:\n    {linger_cmd()}")
    print(f"Logs: journalctl --user -u {UNIT} -f")
    return 0


def uninstall() -> int:
    try:
        text = _read_unit()
        if text is None:
            print(f"{unit_path()}: not installed, nothing to do.")
            return 0
        if not is_ours(text):
            raise ServiceError(f"{unit_path()} was not written by panescope (no marker line); "
                               "not removing it")
        _systemctl("disable", "--now", UNIT, check=False)  # a unit that never started is fine
        unit_path().unlink()
        _systemctl("daemon-reload", check=False)
    except (ServiceError, OSError) as e:
        print(f"panescope service uninstall: {e}", file=sys.stderr)
        return 1
    print(f"Stopped and removed {UNIT}.")
    return 0


def status() -> int:
    s = inspect()
    unit = {"absent": "not installed", "ours": "installed", "foreign": "present, not written by panescope"}
    print(f"Unit:    {s['path']} ({unit[s['unit']]})" + (f": {s['detail']}" if s.get("detail") else ""))
    if s["unit"] != "absent":
        print(f"Enabled: {s['enabled'] or 'unknown'}")
        print(f"Active:  {s['active'] or 'unknown'}")
    lg = s["linger"]
    print(f"Linger:  {'yes' if lg else 'no' if lg is False else 'unknown'}"
          + ("" if lg else f" (to keep the panel running after logout: {linger_cmd()})"))
    return 0 if s["unit"] == "ours" and s["active"] == "active" else 1


def doctor_checks() -> list[dict]:
    """The ``unit`` and ``linger`` checks of ``panescope doctor`` (same shape as its checks)."""
    s = inspect()
    if not s["systemd"]:
        unit = ("info", "systemctl not found: no systemd user manager; run `panescope serve` yourself", [])
    elif s["unit"] == "absent":
        unit = ("warn", f"not installed ({s['path']})",
                [{"text": "Install and start the user service", "cmd": "panescope service install"}])
    elif s["unit"] == "foreign":
        unit = ("warn", f"{s['path']} exists but was not written by panescope"
                + (f" ({s['detail']})" if s.get("detail") else ""),
                [{"text": "Move it aside, then install the panescope unit", "cmd": "panescope service install"}])
    elif s["active"] == "active":
        unit = ("ok", f"{UNIT} {s['enabled']}, active", [])
    else:
        unit = ("warn", f"{UNIT} installed, {s['enabled'] or 'unknown'}, {s['active'] or 'unknown'}",
                [{"text": "Look at the logs", "cmd": f"journalctl --user -u {UNIT} -n 50"},
                 {"text": "Restart it", "cmd": f"systemctl --user restart {UNIT}"}])
    lg = s["linger"]
    if lg is True:
        ling = ("ok", "on: the service keeps running after logout", [])
    elif lg is False:
        ling = ("warn", "off: the service stops when you log out",
                [{"text": "Enable linger (needs sudo)", "cmd": linger_cmd()}])
    else:
        ling = ("info", "could not be checked (loginctl not available)", [])
    out = []
    for id, title, (st, detail, steps) in (("unit", "User service", unit), ("linger", "Linger", ling)):
        c = {"id": id, "title": title, "status": st, "detail": detail}
        if steps:
            c["steps"] = steps
        out.append(c)
    return out
