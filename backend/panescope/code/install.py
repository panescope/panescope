"""``panescope code install [--force]``: Microsoft's VS Code CLI and the user unit that runs it.

It asks Microsoft's update service for the newest stable CLI of this machine (x64 or arm64), downloads
it, checks it against the SHA-256 that service gives, unpacks it into ``[vscode] install_dir``/
``code-<commit>``, points ``current`` at that folder and writes ``panescope-code.service`` from the
template shipped beside this module (the socket in a mode-0700 runtime folder, no token: D76). The
manager starts the unit on first use (D79). The rules:

* Whose it is: the unit it writes starts with ``MARKER``. A unit without it is not ours and then
  neither is ``current``; both are replaced only with ``--force``. With no unit and no ``current``, or a
  marked unit, it goes ahead.
* Symlinks: a symlink at the unit's path is refused, ``--force`` or not. ``current`` is replaced by
  renaming a new link over it, never followed; a ``current`` that is a real file or folder is refused.
  The unit is written to a temporary file beside it and renamed.
* The archive: a checksum mismatch stops before anything is unpacked; it must hold one regular file
  ``code``, unpacked with tarfile's ``data`` filter into a temporary folder inside ``install_dir``.
* The licence: Microsoft's licence link is printed and the answer read from standard input; anything
  but yes stops before the download.

The only network contact is Microsoft's update service and the download URL it names (https only).
"""
from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import stat
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import IO

import httpx

from .. import __version__, config
from ..cli import service
from .manager import UNIT, _runtime_dir

MARKER = "# Written by `panescope code install`; running it again replaces this file."
TEMPLATE = Path(__file__).with_name("panescope-code.service.in")
UPDATE_URL = "https://update.code.visualstudio.com/api/update/cli-linux-{arch}/stable/latest"
LICENSE_URL = "https://aka.ms/vscode-server-license"
ARCHES = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}
MAX_ARCHIVE = 256 << 20  # the CLI is about 17 MB packed
MAX_BINARY = 512 << 20
TIMEOUT = httpx.Timeout(30.0, read=60.0)
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")


class InstallError(RuntimeError):
    pass


# --- what is there, and whose it is ---------------------------------------------------------

def unit_path() -> Path:
    return service.unit_dir() / UNIT


def install_dir() -> Path:
    return Path(config.value("vscode.install_dir"))


def _kind(p: Path) -> str:
    """``absent``, ``link``, ``file``, ``dir`` or ``other``, from lstat (never follows)."""
    try:
        m = os.lstat(p).st_mode
    except FileNotFoundError:
        return "absent"
    return "link" if stat.S_ISLNK(m) else "file" if stat.S_ISREG(m) else "dir" if stat.S_ISDIR(m) else "other"


def _unit_is_ours(p: Path) -> bool:
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, encoding="utf-8", errors="replace") as f:
        return f.readline().rstrip("\r\n") == MARKER


def check_targets(force: bool) -> bool:
    """Refuse what the rules refuse; True when a unit was there before. Never changes anything."""
    u, cur = unit_path(), install_dir() / "current"
    uk, ck = _kind(u), _kind(cur)
    if uk == "link":
        raise InstallError(f"{u} is a symlink; not replacing it (remove it first, then run this again)")
    if uk not in ("absent", "file"):
        raise InstallError(f"{u} exists and is not a regular file; not touching it")
    if ck not in ("absent", "link"):
        raise InstallError(f"{cur} is a real {'folder' if ck == 'dir' else 'file'}, not a link; not "
                           "touching it (move it aside, then run this again)")
    ours = uk == "file" and _unit_is_ours(u)
    if not force and not ours and not (uk == "absent" and ck == "absent"):
        what = f"{u} was not written by panescope" if uk == "file" else f"{cur} exists but no unit of panescope does"
        raise InstallError(f"{what}; not replacing it. To replace the unit and `current`, run "
                           "`panescope code install --force`")
    return uk == "file"


def check_socket() -> None:
    """The unit always listens on the default socket; a ``[vscode] socket`` elsewhere would leave the panel
    knocking on a path without the 0700 folder around it."""
    want = f"{_runtime_dir()}/panescope-code/code.sock"
    got = config.value("vscode.socket")
    if got and os.path.abspath(got) != want:
        raise InstallError(f"[vscode] socket is {got}, but the unit this writes listens on {want}; "
                           "remove the socket setting (or set it to that path) first")


def _group_is_private(gid: int) -> bool:
    """The user's own group with no other members (a user-private group, where umask 002 is usual)."""
    import grp
    try:
        return gid == os.getgid() and not grp.getgrgid(gid).gr_mem
    except KeyError:
        return False


def check_install_dir(d: Path) -> None:
    """The folder that holds the binary the unit runs: created if missing; writable by the user alone
    (or by the user's own private group)."""
    d.mkdir(mode=0o755, parents=True, exist_ok=True)
    st = os.stat(d)
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o002
            or (st.st_mode & 0o020 and not _group_is_private(st.st_gid))):
        raise InstallError(f"{d} must be a folder of yours that no one else can write to")


def arch(machine: str | None = None) -> str:
    m = (machine or platform.machine()).lower()
    if not sys.platform.startswith("linux") or m not in ARCHES:
        raise InstallError(f"no VS Code CLI for {sys.platform} {m} (Linux x64 and arm64 only)")
    return ARCHES[m]


# --- the licence, the update service, the archive -------------------------------------------

def ask_license(stdin: IO[str], out: IO[str]) -> bool:
    out.write("VS Code's server is Microsoft's program, under Microsoft's licence:\n"
              f"    {LICENSE_URL}\n"
              "Panescope will download it from Microsoft's update service and run it with "
              "--accept-server-license-terms.\nDo you accept the licence? [y/N] ")
    out.flush()
    return stdin.readline().strip().lower() in ("y", "yes")


def _https(r: httpx.Response) -> None:
    if r.url.scheme != "https":
        raise InstallError(f"refusing a non-https address: {r.url}")


def latest(client: httpx.Client, a: str) -> dict:
    """``{"url", "commit", "sha256", "name"}`` from the update service's answer, checked."""
    url = UPDATE_URL.format(arch=a)
    try:
        r = client.get(url)
    except httpx.HTTPError as e:
        raise InstallError(f"{url}: {e}") from None
    if r.status_code != 200:
        raise InstallError(f"{url}: HTTP {r.status_code}")
    try:
        j = r.json()
    except ValueError:
        raise InstallError(f"{url}: not JSON") from None
    got = {"url": j.get("url"), "commit": j.get("version"), "sha256": j.get("sha256hash"),
           "name": j.get("productVersion") or j.get("name") or "?"} if isinstance(j, dict) else {}
    if not (isinstance(got.get("commit"), str) and COMMIT_RE.fullmatch(got["commit"])
            and isinstance(got.get("sha256"), str) and SHA256_RE.fullmatch(got["sha256"])
            and isinstance(got.get("url"), str) and got["url"].startswith("https://")):
        raise InstallError(f"{url}: the answer lacks an https url, a 40-hex version or a sha256hash")
    return got


def download(client: httpx.Client, url: str, dest: IO[bytes]) -> str:
    """Stream ``url`` into ``dest``; the SHA-256 of what came."""
    h = hashlib.sha256()
    n = 0
    try:
        with client.stream("GET", url) as r:
            if r.status_code != 200:
                raise InstallError(f"{url}: HTTP {r.status_code}")
            for chunk in r.iter_bytes():
                n += len(chunk)
                if n > MAX_ARCHIVE:
                    raise InstallError(f"{url}: larger than {MAX_ARCHIVE >> 20} MiB; stopped")
                h.update(chunk)
                dest.write(chunk)
    except httpx.HTTPError as e:
        raise InstallError(f"{url}: {e}") from None
    return h.hexdigest()


def unpack(archive: Path, into: Path) -> None:
    """One regular file ``code`` from ``archive`` into the empty folder ``into`` (data filter)."""
    if not hasattr(tarfile, "data_filter"):
        raise InstallError("this Python lacks tarfile's data filter (3.11.4 or newer needed)")
    try:
        with tarfile.open(archive, "r:*") as tf:
            members = tf.getmembers()
            if len(members) != 1 or members[0].name.removeprefix("./") != "code" or not members[0].isreg():
                names = ", ".join(m.name for m in members[:5])
                raise InstallError(f"the archive must hold one regular file `code`; it holds: {names or 'nothing'}")
            if members[0].size > MAX_BINARY:
                raise InstallError("the archive's `code` is implausibly large; stopped")
            tf.extractall(into, members=members, filter="data")
    except (tarfile.TarError, OSError) as e:
        raise InstallError(f"unpacking the archive: {e}") from None
    code = into / "code"
    if _kind(code) != "file":
        raise InstallError("the unpacked `code` is not a regular file")
    os.chmod(code, 0o755)


# --- writing --------------------------------------------------------------------------------

def render_unit(d: Path, commit: str) -> str:
    if not COMMIT_RE.fullmatch(commit):
        raise InstallError(f"bad commit {commit!r}")
    exe = service._sd_arg(str((d / "current" / "code").absolute()))
    return (TEMPLATE.read_text(encoding="utf-8").replace("@MARKER@", MARKER)
            .replace("@EXEC@", exe).replace("@COMMIT@", commit))


def _place(tmp: Path, target: Path) -> None:
    """Move the unpacked folder to ``code-<commit>``; an earlier folder of the same commit (one regular
    ``code`` only) is swapped out and removed; anything else there is refused."""
    k = _kind(target)
    if k == "absent":
        os.rename(tmp, target)
        return
    if k != "dir" or sorted(os.listdir(target)) != ["code"] or _kind(target / "code") != "file":
        raise InstallError(f"{target} exists and is not an earlier install (one file `code`); "
                           "move it aside, then run this again")
    old = Path(tempfile.mkdtemp(prefix=".old-", dir=target.parent))
    os.rename(target, old / "x")
    os.rename(tmp, target)
    shutil.rmtree(old, ignore_errors=True)


def _unlink_quiet(p: Path) -> None:
    try:
        os.unlink(p)
    except FileNotFoundError:
        pass


def link_current(d: Path, name: str) -> None:
    """``current`` → ``name`` by renaming a new link over it (never followed, never written through)."""
    tmp = d / f".current.tmp-{os.getpid()}"
    _unlink_quiet(tmp)
    os.symlink(name, tmp)
    try:
        if _kind(d / "current") not in ("absent", "link"):
            raise InstallError(f"{d / 'current'} became a real file or folder; not touching it")
        os.replace(tmp, d / "current")
    except BaseException:
        _unlink_quiet(tmp)
        raise


def write_unit(text: str, keep_foreign: bool) -> None:
    u = unit_path()
    u.parent.mkdir(parents=True, exist_ok=True)
    tmp = u.parent / f".{UNIT}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        if _kind(u) == "link":
            raise InstallError(f"{u} became a symlink; not replacing it")
        if keep_foreign and _kind(u) == "file":
            os.replace(u, u.with_name(UNIT + ".bak"))  # a rename: a .bak that is a link is replaced, never followed
        os.replace(tmp, u)
    except BaseException:
        _unlink_quiet(tmp)
        raise


def daemon_reload() -> None:
    import subprocess
    argv = [*config.value("vscode.systemctl").split(), "daemon-reload"]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise InstallError(f"{' '.join(argv)}: {e}") from None
    if r.returncode != 0:
        raise InstallError(f"{' '.join(argv)}: {(r.stderr or r.stdout).strip() or f'exit {r.returncode}'}")


# --- the command ----------------------------------------------------------------------------

def _transport() -> httpx.BaseTransport | None:
    """None: httpx's own transport (the network). Tests replace it."""
    return None


def run(force: bool = False, *, stdin: IO[str] | None = None, out: IO[str] | None = None,
        transport: httpx.BaseTransport | None = None, machine: str | None = None) -> int:
    stdin = stdin or sys.stdin
    out = out or sys.stdout
    try:
        d = install_dir()
        a = arch(machine)
        check_socket()
        had_unit = check_targets(force)
        foreign = had_unit and not _unit_is_ours(unit_path())
        if not ask_license(stdin, out):
            print("\nNot accepted; nothing was downloaded or changed.", file=out)
            return 1
        check_install_dir(d)
        with httpx.Client(transport=transport or _transport(), timeout=TIMEOUT, follow_redirects=True,
                          headers={"User-Agent": f"panescope/{__version__}"},
                          event_hooks={"response": [_https]}) as client:
            rel = latest(client, a)
            print(f"VS Code CLI {rel['name']} ({rel['commit']}) for linux-{a}", file=out)
            tmp = Path(tempfile.mkdtemp(prefix=".install-", dir=d))
            try:
                archive = tmp / "cli.tar.gz"
                with open(archive, "xb") as f:
                    got = download(client, rel["url"], f)
                if got != rel["sha256"]:
                    raise InstallError(f"checksum mismatch: the update service says {rel['sha256']}, "
                                       f"the download is {got}; nothing was unpacked")
                unpacked = tmp / "code-dir"
                unpacked.mkdir(mode=0o755)
                unpack(archive, unpacked)
                check_targets(force)  # once more, right before anything is replaced
                name = f"code-{rel['commit']}"
                _place(unpacked, d / name)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        link_current(d, name)
        (Path.home() / ".local" / "share" / "panescope-code").mkdir(mode=0o700, parents=True, exist_ok=True)
        write_unit(render_unit(d, rel["commit"]), keep_foreign=foreign)
        daemon_reload()
    except (InstallError, OSError, config.ConfigError) as e:
        print(f"panescope code install: {e}", file=sys.stderr)
        return 1
    print(f"Installed {d / name}, linked {d / 'current'}, wrote {unit_path()}"
          + (f" (the old one kept as {UNIT}.bak)" if foreign else "") + ".", file=out)
    if not config.value("vscode.enabled"):
        print("VS Code is turned off in panescope.toml: set `enabled = true` under [vscode] and restart the panel.",
              file=out)
    if had_unit:
        print(f"A VS Code already running keeps its old version until `systemctl --user restart {UNIT}`.", file=out)
    print("“Open in VS Code” on a project starts it; the first start downloads the matching server from Microsoft.",
          file=out)
    return 0
