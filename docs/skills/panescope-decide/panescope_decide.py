#!/usr/bin/env python3
"""panescope_decide: post, list, show and withdraw decisions on a Panescope decision page, from any
machine. One file, Python 3.10 or later, standard library only (Linux, macOS, Windows).

    python3 panescope_decide.py post question.json     # prints the new id; '-' reads stdin
    python3 panescope_decide.py list [--open] [--json] [--folder DIR | --all]
    python3 panescope_decide.py show ID [--json]
    python3 panescope_decide.py withdraw ID

Exit codes, those of ``panescope decide``: 0 done; 2 refused, unknown, or the panel cannot be
reached or trusted; 3 an answer the panel could not verify (never act on it).

The config is ``~/.config/panescope-decide/config.json`` (on Windows the same path under the user's
home), one of:

    {"url": "https://panel.example.org"}       # another machine: cert.pem and key.pem beside it
    {"command": ["panescope", "decide"]}        # the Panescope machine itself: run that command

``url`` takes ``"server_ca"`` too: a CA file (beside the config, or an absolute path) that signed
the panel's certificate, in place of the system's CAs. The certificate must be a decisions
certificate (``OU=decisions``); its name (``CN``) is the machine's. On Linux and macOS the client
refuses a key that others can read and a config, a certificate or a folder that others can write.

Requests keep to what a strict proxy in front of the panel lets through: no ``%``, ``..`` or ``//``
in the request line and a query only on the list, of plain characters; a folder that does not fit
is filtered here instead. The key is handed to the TLS library and never read or printed here.
"""
from __future__ import annotations

import argparse
import http.client
import json
import ntpath
import os
import posixpath
import re
import ssl
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

REFUSED, NOT_VERIFIED = 2, 3
MAX_POST = 64 * 1024            # the panel's cap on a request body
MAX_REPLY = 16 << 20
MAX_CONFIG = 64 * 1024
DEADLINE = 60.0                 # seconds for a whole request, however slowly the panel answers
READ_TIMEOUT = 30.0             # seconds for one read of the socket
ID_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}")
MACHINE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
QUERY_SAFE = re.compile(r"[A-Za-z0-9_.~:/-]*")  # sent as is: nothing the server would decode
SCOPE = "decisions"
CN, OU = b"\x55\x04\x03", b"\x55\x04\x0b"       # the OIDs 2.5.4.3 and 2.5.4.11, DER


class Fail(Exception):
    """One line for stderr, then exit ``code``."""

    def __init__(self, msg: str, code: int = REFUSED):
        super().__init__(msg)
        self.code = code


GATE_WORDS = {"refused: no reason given", "refused: forbidden", "refused: unauthorized", "refused: not authenticated"}
SHAPE = "the panel's reply is not of the expected shape (another Panescope version?)"


def _utf8(v: str, name: str) -> str:
    """Refuse a lone surrogate (a non-UTF-8 byte in a path, or a \\ud800 escape): it cannot be sent."""
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        raise Fail(f"refused: {name}: lone surrogate (not valid UTF-8)") from None
    return v


def config_path() -> Path:
    return Path.home() / ".config" / "panescope-decide" / "config.json"


# ------------------------------------------------------------------ config

def _private(p: Path, *, readable: bool) -> None:
    """POSIX only: owned by this user, writable by nobody else; ``readable``: readable by nobody
    else either. Windows has no such bits: the profile folder's access list stands in."""
    st = p.stat()
    bad = 0o077 if not readable else 0o022
    if st.st_uid != os.getuid() or st.st_mode & bad:
        want = ("yours and readable by you alone (chmod 600)" if not readable else
                f"yours and writable by you alone (chmod {700 if p.is_dir() else 600})")
        raise Fail(f"{p}: mode {st.st_mode & 0o777:o}, owner uid {st.st_uid}: it must be {want}")


def load_config(path: Path | None = None, posix: bool = os.name == "posix") -> dict:
    path = path or config_path()
    try:
        if posix:
            _private(path.parent, readable=True)
            _private(path, readable=True)
        with open(path, "rb") as f:
            raw = f.read(MAX_CONFIG + 1)
    except FileNotFoundError:
        raise Fail(f"no config at {path} (see the skill's set-up)") from None
    except OSError as e:
        raise Fail(f"{path}: {e.strerror or e}") from None
    try:
        cfg = json.loads(raw.decode("utf-8-sig")) if len(raw) <= MAX_CONFIG else None
    except (UnicodeDecodeError, ValueError):
        cfg = None
    if not isinstance(cfg, dict):
        raise Fail(f"{path}: not a JSON object")
    unknown = sorted(set(cfg) - {"url", "command", "server_ca"})
    if unknown or ("url" in cfg) == ("command" in cfg) or ("server_ca" in cfg and "url" not in cfg):
        raise Fail(f"{path}: give either \"url\" (with an optional \"server_ca\") or \"command\""
                   + (f"; unknown: {', '.join(map(str, unknown))}" if unknown else ""))
    if "command" in cfg:
        cmd = cfg["command"]
        if not (isinstance(cmd, list) and cmd and all(isinstance(c, str) and c for c in cmd)):
            raise Fail(f"{path}: \"command\" must be a list of words, e.g. [\"panescope\", \"decide\"]")
        return {"command": cmd}
    host, port, origin = parse_url(cfg["url"])
    out = {"host": host, "port": port, "origin": origin, "cert": path.parent / "cert.pem",
           "key": path.parent / "key.pem", "server_ca": None}
    if "server_ca" in cfg:
        if not (isinstance(cfg["server_ca"], str) and cfg["server_ca"]):
            raise Fail(f"{path}: \"server_ca\" must be a file name")
        out["server_ca"] = path.parent / cfg["server_ca"]
    try:
        for name in ("cert", "key") + (("server_ca",) if out["server_ca"] else ()):
            if posix:
                _private(out[name], readable=name != "key")
            elif not out[name].is_file():
                raise FileNotFoundError(out[name])
    except FileNotFoundError as e:
        raise Fail(f"{e.filename or e}: missing") from None
    out["machine"] = machine_of(out["cert"])
    return out


def parse_url(u: object) -> tuple[str, int, str]:
    """(host, port, origin) of ``https://host[:port]``; anything else is refused."""
    if not (isinstance(u, str) and re.fullmatch(r"[\x21-\x7e]+", u)):
        raise Fail("url: expected an address like https://panel.example.org")
    p = urllib.parse.urlsplit(u)
    if p.scheme != "https":
        raise Fail("url: only https:// addresses are used (the certificate and the answers travel over it)")
    try:
        port = p.port or 443
    except ValueError:
        raise Fail("url: not a port number") from None
    if not p.hostname or p.username or p.password or p.query or p.fragment or p.path not in ("", "/"):
        raise Fail("url: give the panel's address alone: https://host or https://host:port")
    shown = f"[{p.hostname}]" if ":" in p.hostname else p.hostname
    return p.hostname, port, "https://" + shown + ("" if port == 443 else f":{port}")


# ------------------------------------------------------------------ the certificate's name

def _tlv(b: bytes, i: int) -> tuple[int, int, int]:
    """(tag, start, end) of the DER element at ``i``."""
    tag, n, i = b[i], b[i + 1], i + 2
    if n & 0x80:
        k = n & 0x7F
        if not 1 <= k <= 4:
            raise ValueError("length")
        n, i = int.from_bytes(b[i:i + k], "big"), i + k
    if i + n > len(b):
        raise ValueError("truncated")
    return tag, i, i + n


def _kids(b: bytes, start: int, end: int) -> list[tuple[int, int, int]]:
    out, i = [], start
    while i < end:
        out.append(_tlv(b, i))
        i = out[-1][2]
    return out


def subject(pem: str) -> list[tuple[bytes, str]]:
    """The subject of the first certificate in ``pem``, as (OID, value) pairs."""
    m = re.search(r"-----BEGIN CERTIFICATE-----[^-]+-----END CERTIFICATE-----", pem)
    if not m:
        raise ValueError("no certificate")
    der = ssl.PEM_cert_to_DER_cert(m.group(0))
    _, s, e = _tlv(der, 0)
    _, s, e = _tlv(der, s)                       # tbsCertificate
    tbs = _kids(der, s, e)
    first = 1 if tbs[0][0] == 0xA0 else 0        # [0] version
    _, s, e = tbs[first + 4]                     # serial, signature, issuer, validity, subject
    out = []
    for _, rs, re_ in _kids(der, s, e):          # each RDN (a SET)
        for _, as_, ae in _kids(der, rs, re_):   # each type and value
            (_, os_, oe), (_, vs, ve) = _kids(der, as_, ae)[:2]
            out.append((der[os_:oe], der[vs:ve].decode("utf-8")))
    return out


def machine_of(cert: Path) -> str:
    """The machine's name, from a decisions certificate; anything else is refused."""
    try:
        names = subject(cert.read_text("ascii"))
    except (OSError, ValueError, IndexError):
        raise Fail(f"{cert}: cannot read the certificate's name") from None
    cns = [v for o, v in names if o == CN]
    ous = [v for o, v in names if o == OU]
    if ous != [SCOPE]:
        raise Fail(f"{cert}: not a decisions certificate (OU={SCOPE}); a full-access one opens the whole "
                   "panel and does not belong on another machine")
    if len(cns) != 1 or not MACHINE_RE.fullmatch(cns[0]):
        raise Fail(f"{cert}: the certificate's name is not a machine name")
    return cns[0]


# ------------------------------------------------------------------ folders

DRIVE = re.compile(r"/?([A-Za-z]):(?=[\\/]|$)")


def server_folder(p: object, windows: bool = os.name == "nt") -> str:
    """A folder as the panel stores it: absolute, normalized; a Windows folder as ``/C:/Users/...``."""
    if not isinstance(p, str) or not p:
        raise Fail("folder: expected an absolute path")
    _utf8(p, "folder")
    if windows:
        m = DRIVE.match(p)
        if not m:
            raise Fail("folder: a Windows folder must start with a drive, e.g. C:\\Users\\alex\\shop")
        p = m.group(1).upper() + ":" + ntpath.normpath("\\" + p[m.end():].lstrip("\\/")).replace("\\", "/")
        return posixpath.normpath("/" + p)
    if not p.startswith("/"):
        raise Fail("folder: must be an absolute path")
    p = posixpath.normpath(p)
    return "/" + p.lstrip("/") if p.startswith("//") else p


def current_folder(windows: bool = os.name == "nt") -> str:
    """The folder as the user sees it: ``$PWD`` when it names the working directory, else that."""
    cwd = os.getcwd()
    pwd = os.environ.get("PWD", "")
    if not windows and pwd.startswith("/"):
        try:
            if os.path.samefile(pwd, cwd):
                return server_folder(pwd, windows)
        except OSError:
            pass
    return server_folder(cwd, windows)


def machine_home(folder: str) -> str | None:
    """A machine's home folder from the shape of one of its folders (the panel's rule)."""
    p = folder.split("/")
    if len(p) >= 3 and p[1] in ("home", "Users") and p[2]:
        return "/".join(p[:3])
    if len(p) >= 4 and len(p[1]) == 2 and p[1][1] == ":" and p[2] == "Users" and p[3]:
        return "/".join(p[:4])
    return "/root" if len(p) >= 2 and p[1] == "root" else None


def connected(f: str, g: str | None, home: str | None) -> bool:
    """The panel's rule: G is F, lies below F, or lies above F and is the home folder or below it."""
    def below(c: str, p: str) -> bool:
        return c != "/" if p == "/" else c.startswith(p + "/")
    if g is None:
        return False
    return g == f or below(g, f) or (home is not None and below(f, g) and (g == home or below(g, home)))


# ------------------------------------------------------------------ requests

def check_line(method: str, path: str) -> None:
    """Refuse, before sending, what the layer in front of the panel would refuse."""
    base, sep, query = path.partition("?")
    if base == "/api/decisions":
        ok = method == "POST" and not sep or method == "GET" and (
            not sep or re.fullmatch(r"machine=[a-z0-9-]+(&folder=[A-Za-z0-9_.~:/-]+)?", query) is not None)
    else:
        ok = method in ("GET", "DELETE") and not sep and re.fullmatch(r"/api/decisions/" + ID_RE.pattern, base)
    if not ok or "%" in path or ".." in path or "//" in path:
        raise Fail(f"internal: refusing to send {method} {path}")


def _no_password() -> bytes:
    raise Fail("key.pem is encrypted: the client needs the key without a password")


def request(cfg: dict, method: str, path: str, body: bytes | None = None) -> tuple[int, object]:
    check_line(method, path)
    try:
        ctx = ssl.create_default_context(cafile=str(cfg["server_ca"]) if cfg["server_ca"] else None)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(cfg["cert"]), str(cfg["key"]), password=_no_password)
    except Fail:
        raise
    except (ssl.SSLError, OSError, ValueError) as e:
        raise Fail(f"cert.pem, key.pem or server_ca cannot be loaded ({type(e).__name__}): they must be PEM "
                   "files, the key unencrypted and matching the certificate") from None
    headers = {"Accept": "application/json", "User-Agent": "panescope-decide/1"}
    if method != "GET":
        headers.update({"Origin": cfg["origin"], "Content-Type": "application/json"})
    conn = http.client.HTTPSConnection(cfg["host"], cfg["port"], context=ctx, timeout=READ_TIMEOUT)
    done: dict = {}

    def exchange() -> None:
        try:
            conn.request(method, path, body=body, headers=headers)
            r = conn.getresponse()
            done["reply"] = (r.status, r.read(MAX_REPLY + 1))
        except BaseException as e:  # handed to the caller below
            done["error"] = e

    worker = threading.Thread(target=exchange, daemon=True)
    worker.start()
    worker.join(DEADLINE)
    if worker.is_alive():  # a panel that answers a byte at a time: give up; the thread ends with the process
        raise Fail(f"{cfg['origin']} did not answer within {DEADLINE:g} seconds")
    try:
        if "error" in done:
            raise done["error"]
        status, data = done["reply"]
    except ssl.SSLCertVerificationError as e:
        raise Fail(f"the panel's certificate is not trusted ({e.verify_message}): check url and server_ca") from None
    except ssl.SSLError as e:
        raise Fail(f"the TLS connection failed ({e.reason or e}): the panel may have refused this machine's "
                   "certificate (revoked, expired or of another CA)") from None
    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, http.client.RemoteDisconnected):
        raise Fail(f"{cfg['origin']} closed the connection: the panel may have refused this machine's "
                   "certificate (revoked, expired or of another CA)") from None
    except (OSError, http.client.HTTPException) as e:
        raise Fail(f"cannot reach {cfg['origin']}: {e}") from None
    finally:
        conn.close()
    try:
        return status, json.loads(data.decode("utf-8")) if len(data) <= MAX_REPLY else None
    except (UnicodeDecodeError, ValueError, RecursionError):
        return status, None


def _plain(v: object) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(v))[:300]


def refused(status: int, reply: object, what: str = "") -> Fail:
    detail = reply.get("detail") if isinstance(reply, dict) else None
    given = isinstance(detail, str) and detail.strip() != ""
    detail = _plain(detail if given else "no reason given")
    if not detail.startswith("refused"):
        detail = f"refused: {detail}"
    if status in (401, 403) and detail.lower() in GATE_WORDS:  # the gate's bare word: likely the certificate
        return Fail(f"{what}{detail} (HTTP {status}: the panel refused this for this machine's certificate; "
                    "it may be revoked)")
    return Fail(f"{what}{detail} (HTTP {status})")


# ------------------------------------------------------------------ the commands

def by(a: dict) -> str:
    """Who answered; anything but a person's full access is marked, so it is never read as theirs."""
    who = _plain(a.get("identity", "?"))
    if a.get("scope") == SCOPE:
        return f"{who} (a machine's decisions certificate, not a person)"
    if a.get("scope") not in (None, "full"):
        return f"{who} (scope {_plain(a['scope'])}, not a person)"
    return who


def show_text(s: dict) -> str:
    """The text of ``panescope decide show``."""
    head = f"{s['id']}  [{s['status']}]  {s['asked_by']['phase']} / {s['asked_by']['step']}"
    where = f"folder: {s.get('folder') or '(none)'}" + (f"\nmachine: {s['machine']}" if s.get("machine") else "")
    problem = s.get("problem") or "the panel found no audit record that matches it"
    if s["kind"] == "flag":
        lines = [head, where, "kind: flag", f"chosen: {s['chosen']}", f"why: {s['why']}"]
        o = s.get("objection")
        if s["status"] == "objected":
            lines.append(f"objection by {by(o)} at {o['at']}")
            lines += [f"comment: {o['comment']}"] if o.get("comment") else []
        elif s["status"] == "unverified":
            lines.append(f"objection not verified: {problem}")
        elif s["status"] == "expired":
            lines.append(f"expired at {s['expires']}: nobody objected, so it is accepted")
        else:
            lines.append(f"open; expires (is accepted) at {s['expires']} unless the user objects")
        return "\n".join(lines)
    lines = [head, where, f"kind: {s['kind']}", f"question: {s['question']}"]
    if s["kind"] == "risk":
        lines += [f"accepted: {s['accepted']}", f"could affect: {s['could_affect']}",
                  f"protected by: {s['protected_by']}"]
    lines += [f"context: {s['context']}"] if s.get("context") else []
    for o in s["options"]:
        lines.append(f"  {o['key']}: {o['label']}" + ("  (recommended)" if o["key"] == s["recommendation"] else ""))
    a = s.get("answer")
    if s["status"] == "answered":
        lines.append(f"answer: {a['option']} ({a['label']}) by {by(a)} at {a['at']}")
        lines += [f"comment: {a['comment']}"] if a.get("comment") else []
    elif s["status"] == "unverified":
        lines.append(f"answer not verified: {problem}")
    return "\n".join(lines)


def _json(v: object) -> str:
    """JSON for stdout: ASCII only, so it stays valid JSON whatever the console's encoding."""
    return json.dumps(v, ensure_ascii=True, indent=1)


def _read_post(file: str) -> bytes:
    try:
        if file == "-":
            return sys.stdin.buffer.read(MAX_POST + 1)
        with open(file, "rb") as f:
            return f.read(MAX_POST + 1)
    except OSError as e:
        raise Fail(f"{file}: {e.strerror or e}") from None


def do_post(cfg: dict, args: argparse.Namespace) -> int:
    raw = _read_post(args.file)
    if len(raw) > MAX_POST:
        raise Fail(f"refused: input larger than {MAX_POST} bytes")
    try:
        obj = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise Fail(f"refused: not JSON: {e}") from None
    if not isinstance(obj, dict):
        raise Fail("refused: expected a JSON object")
    own = server_folder(obj["folder"]) if "folder" in obj else None
    given = server_folder(args.folder) if args.folder is not None else None
    if own and given and own != given:
        raise Fail("refused: folder: the JSON and --folder name different folders")
    obj["folder"] = own or given or current_folder()
    body = _utf8(json.dumps(obj, ensure_ascii=False), "the JSON").encode("utf-8")
    if len(body) > MAX_POST:
        raise Fail(f"refused: input larger than {MAX_POST} bytes")
    status, reply = request(cfg, "POST", "/api/decisions", body)
    did = reply.get("id") if isinstance(reply, dict) else None
    if status != 201 or not isinstance(did, str) or not ID_RE.fullmatch(did):
        raise refused(status, reply)
    print(did, flush=True)
    return 0


def do_list(cfg: dict, args: argparse.Namespace) -> int:
    folder = None if args.all else server_folder(args.folder) if args.folder is not None else current_folder()
    path = "/api/decisions" if args.all else f"/api/decisions?machine={cfg['machine']}"
    here = folder is not None and not (QUERY_SAFE.fullmatch(folder) and ".." not in folder)
    if folder is not None and not here:
        path += f"&folder={folder}"
    status, reply = request(cfg, "GET", path)
    if status != 200 or not isinstance(reply, dict):
        raise refused(status, reply)
    try:
        items = sorted(reply.get("decisions", []) + reply.get("flags", []), key=lambda s: s["id"], reverse=True)
        if here:  # a folder the request line cannot carry: the panel's rule, applied on this side
            items = [s for s in items if s.get("machine") == cfg["machine"]
                     and connected(folder, s.get("folder"), machine_home(folder))]
        if args.open:
            items = [s for s in items if s["status"] == "open"]
        rows = [_json(items)] if args.json else [_row(s) for s in items]
    except (KeyError, TypeError, AttributeError, IndexError, ValueError):
        raise Fail(SHAPE) from None
    for row in rows:
        print(row)
    return 0


def _row(s: dict) -> str:
    text = ((s["chosen"] if s["kind"] == "flag" else s["question"]).splitlines() or [""])[0][:100]
    where = s.get("folder") or "-"
    where = f"{s['machine']}:{where}" if s.get("machine") else where
    return f"{s['id']}  {s['kind']:<8}  {s['status']:<10}  {text}  {where}"


def _id(did: str) -> str:
    if not ID_RE.fullmatch(did):
        raise Fail(f"no decision {_plain(did)}")
    return did


def do_show(cfg: dict, args: argparse.Namespace) -> int:
    status, reply = request(cfg, "GET", f"/api/decisions/{_id(args.id)}")
    if status == 404:
        raise Fail(f"no decision {args.id}")
    if status != 200 or not isinstance(reply, dict) or reply.get("id") != args.id:
        raise refused(status, reply, f"{args.id}: ")
    unverified = reply.get("status") == "unverified"
    try:
        text = _json(reply) if args.json else show_text(reply)
    except (KeyError, TypeError, AttributeError, IndexError, ValueError):
        if not unverified:  # an unverified one keeps exit 3 whatever its shape
            raise Fail(SHAPE) from None
        text = None
        print(f"decide: {SHAPE}", file=sys.stderr)
    if text is not None:
        print(text)
    if unverified:
        print("decide: answer not verified: do not act on it; tell the user", file=sys.stderr)
        return NOT_VERIFIED
    return 0


def do_withdraw(cfg: dict, args: argparse.Namespace) -> int:
    status, reply = request(cfg, "DELETE", f"/api/decisions/{_id(args.id)}")
    if status == 404:
        raise Fail(f"no decision {args.id}")
    if status != 200:
        raise refused(status, reply, f"{args.id}: ")
    print(f"withdrawn: {args.id}")
    return 0


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="panescope_decide.py",
                                 description="Post decisions to a Panescope decision page and read the answers.")
    sub = ap.add_subparsers(dest="cmd", metavar="ACTION", required=True)
    p = sub.add_parser("post", help="post a decision from a JSON file ('-' = stdin); prints its id")
    p.add_argument("file")
    p.add_argument("--folder", metavar="DIR", help="the folder it is filed under (default: the current folder)")
    p = sub.add_parser("list", help="this folder's decisions, those below it and above it up to the home folder")
    p.add_argument("--open", action="store_true", help="open ones only")
    p.add_argument("--json", action="store_true")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--folder", metavar="DIR", help="list from this folder instead of the current one")
    g.add_argument("--all", action="store_true", help="every decision, whatever its folder or machine")
    p = sub.add_parser("show", help="one decision and its answer")
    p.add_argument("id")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("withdraw", help="take back a post nobody answered or objected to")
    p.add_argument("id")
    return ap


def run(argv: list[str], args: argparse.Namespace) -> int:
    cfg = load_config()
    if "command" in cfg:  # the Panescope machine itself: the local command, its output and exit code
        try:
            return subprocess.run(cfg["command"] + argv).returncode
        except OSError as e:
            raise Fail(f"cannot run {cfg['command'][0]}: {e.strerror or e}") from None
    return {"post": do_post, "list": do_list, "show": do_show, "withdraw": do_withdraw}[args.cmd](cfg, args)


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="backslashreplace")  # a console that cannot show a character
        except (AttributeError, ValueError, OSError):
            pass
    argv = sys.argv[1:] if argv is None else argv
    args = parser().parse_args(argv)
    try:
        return run(argv, args)
    except Fail as e:
        print(f"decide: {e}", file=sys.stderr)
        return e.code
    except KeyboardInterrupt:
        print("decide: interrupted", file=sys.stderr)
        return REFUSED
    except Exception as e:  # the last resort: one line with the kind of error only, never a value or the key
        print(f"decide: internal error ({type(e).__name__})", file=sys.stderr)
        return REFUSED


if __name__ == "__main__":
    sys.exit(main())
