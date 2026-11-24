"""``panescope decide post | list | show | withdraw``: post questions to the decision page and read
the answers.

Decisions are files in ``<state dir>/decisions`` (the instance's config, as every other command finds
it): this module writes ``<id>.json`` and reads, never writes, answers. The format, the limits and
the audit check come from ``panescope.decisions.schema``, the code the backend uses, so both sides
find the same directory and judge files the same way. A post that carries answer fields is refused.
``show`` reports an answer only when its audit record matches and the decision file still has the
hash the answer recorded; otherwise it says "answer not verified" and exits 3. Any failure on one
file is a refusal or a skip, never a traceback.

Kinds: a ``risk`` is a decision with three more fields; a ``flag`` (what was chosen and why) takes
an objection, which ``show`` reports exactly as it reports an answer, or it expires (accepted after
``schema.FLAG_DAYS``). ``withdraw`` moves a post nobody answered or objected to into ``withdrawn/``
(no list reads it), under the same directory lock the backend holds while it writes an answer.

Folders (``panescope.decisions.folders``): ``post`` files a decision under the folder it is
posted from (``$PWD`` as the user sees it, or the JSON's ``folder``, or ``--folder``); ``list`` shows
the decisions connected to the current folder (``--folder DIR`` another, ``--all`` every one) by the
rule the API uses; ``show ID`` works from any folder. The id stays the first field of ``list`` and
the folder is the last (``-`` for none).

Machines: a post that another machine made over the API (``POST /api/decisions`` with a decisions
certificate) carries ``machine``; a folder list shows only this server's posts, ``--all`` shows
them too, with the folder as ``<machine>:<folder>``, and ``show`` names the machine. An answer
given with a decisions certificate is shown as a machine's, never a person's. Posting and
withdrawing run ``panescope.decisions.posting``, the code the API's routes run.

Exit codes: 0 done; 2 refused input, unknown or malformed decision; 3 answer not verified.

A wrapper may add its own subcommands and options (``add_arguments`` returns the subparsers) and
act after a post (``run(args, after_post=...)``); this module sends nothing anywhere.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Callable

from panescope.decisions import folders, posting, schema
from panescope.decisions.posting import new_id, post_folder  # noqa: F401 (re-exported for wrappers)
from panescope.decisions.schema import Invalid

NOT_VERIFIED = 3


def decisions_dir() -> Path:
    return schema.decisions_dir()


def post(obj: object, d: Path, folder: str | None = None) -> str:
    """Validate a decision, file it under its folder (``posting.post_folder``), give it an id and a
    time, write it exclusively; the id. The API's post route runs the same code."""
    return posting.post(obj, d, folder)


def withdraw(d: Path, did: str) -> None:
    """``posting.withdraw``: any post, whichever machine posted it (the API's route holds a
    decisions certificate to its own machine's posts)."""
    posting.withdraw(d, did)


def state(d: Path, did: str) -> dict:
    """The decision with ``kind``, ``sha256``, ``status`` (open | answered | unverified; a flag:
    open | objected | expired | unverified) and ``answer`` (a flag: ``objection`` and ``expires``),
    plus ``problem`` when unverified; Invalid or FileNotFoundError for a bad, unknown or malformed
    decision."""
    dec, sha = schema.load_decision_hashed(d, did)
    status, ans, problem = schema.answer_state(d, dec, sha)
    kind = schema.kind_of(dec)
    out = {**dec, "kind": kind, "sha256": sha, "status": status, "folder": folders.effective(dec, _unfiled()),
           "machine": dec.get("machine")}
    if kind == "flag":
        out.update(objection=ans, expires=schema.flag_expires(dec).isoformat(timespec="seconds"))
    else:
        out["answer"] = ans
    if problem:
        out["problem"] = problem
    return out


def _unfiled() -> str | None:
    from panescope import config
    return config.value("decisions.unfiled_folder")


def listing(d: Path, folder: str | None = None) -> tuple[list[dict], int]:
    """(readable decisions newest first, number of files skipped); ``folder`` (normalized; None =
    all): only those ``folders.shown`` connects to it, the rule the API uses (a folder is one of
    this server's, so another machine's posts appear only in a list of all)."""
    try:
        names = os.listdir(d)
    except FileNotFoundError:
        return [], 0
    unfiled = _unfiled()
    home = folders.home_folder() if folder is not None else ""
    out, skipped = [], 0
    for did in sorted((n[:-5] for n in names if n.endswith(".json") and schema.ID_RE.fullmatch(n[:-5])),
                      reverse=True):
        try:
            s = state(d, did)
            if folders.shown(s, folder, home, unfiled):
                out.append(s)
        except FileNotFoundError:
            continue  # removed since the listing
        except Exception as e:  # noqa: BLE001 - one untrusted file never stops the list
            print(f"decide: {did} skipped: {e}", file=sys.stderr)
            skipped += 1
    return out, skipped


def _by(a: dict) -> str:
    """Who answered or objected; a decisions certificate's answer is marked as a machine's."""
    if a.get("scope") == schema.SCOPE_DECISIONS:
        return f"{a['identity']} (a machine's decisions certificate, not a person)"
    return a["identity"]


def _headline(s: dict) -> str:
    return s["chosen"] if s["kind"] == "flag" else s["question"]


def _show_text(s: dict) -> str:
    head = f"{s['id']}  [{s['status']}]  {s['asked_by']['phase']} / {s['asked_by']['step']}"
    where = f"folder: {s['folder'] or '(none)'}"
    if s.get("machine"):
        where += f"\nmachine: {s['machine']}"
    if s["kind"] == "flag":
        lines = [head, where, "kind: flag", f"chosen: {s['chosen']}", f"why: {s['why']}"]
        o = s.get("objection")
        if s["status"] == "objected":
            lines.append(f"objection by {_by(o)} at {o['at']}")
            if o["comment"]:
                lines.append(f"comment: {o['comment']}")
        elif s["status"] == "unverified":
            lines.append(f"objection not verified: {s['problem']}")
        elif s["status"] == "expired":
            lines.append(f"expired at {s['expires']}: nobody objected, so it is accepted")
        else:
            lines.append(f"open; expires (is accepted) at {s['expires']} unless the user objects")
        return "\n".join(lines)
    lines = [head, where, f"kind: {s['kind']}", f"question: {s['question']}"]
    if s["kind"] == "risk":
        lines += [f"accepted: {s['accepted']}", f"could affect: {s['could_affect']}",
                  f"protected by: {s['protected_by']}"]
    if s["context"]:
        lines.append(f"context: {s['context']}")
    for o in s["options"]:
        mark = "  (recommended)" if o["key"] == s["recommendation"] else ""
        lines.append(f"  {o['key']}: {o['label']}{mark}")
    a = s.get("answer")
    if s["status"] == "answered":
        lines.append(f"answer: {a['option']} ({a['label']}) by {_by(a)} at {a['at']}")
        if a["comment"]:
            lines.append(f"comment: {a['comment']}")
    elif s["status"] == "unverified":
        lines.append(f"answer not verified: {s['problem']}")
    return "\n".join(lines)


def add_arguments(ap: argparse.ArgumentParser) -> argparse._SubParsersAction:
    """The options and subcommands on ``ap``; the subparsers, for a wrapper to extend."""
    ap.add_argument("--dir", type=Path, help="the decisions directory (default: <state dir>/decisions)")
    sub = ap.add_subparsers(dest="decide_cmd", metavar="ACTION", required=True)
    p = sub.add_parser("post", help="post a decision from a JSON file ('-' = stdin); prints its id")
    p.add_argument("file")
    p.add_argument("--folder", metavar="DIR",
                   help="the folder it is filed under (absolute; default: the current folder)")
    p = sub.add_parser("list", help="list the decisions of this folder, the folders below it and those above "
                                    "it up to the home folder, newest first")
    p.add_argument("--open", action="store_true", help="open ones only")
    p.add_argument("--json", action="store_true")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--folder", metavar="DIR", help="list from this folder (absolute) instead of the current one")
    g.add_argument("--all", action="store_true", help="every decision, whatever its folder")
    p = sub.add_parser("show", help="one decision and its answer")
    p.add_argument("id")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("withdraw", help="take back a post nobody answered or objected to (moves it to withdrawn/)")
    p.add_argument("id")
    return sub


def _read_post(file: str) -> bytes:
    if file == "-":
        return sys.stdin.buffer.read(schema.MAX_FILE + 1)
    with open(file, "rb") as f:
        return f.read(schema.MAX_FILE + 1)


def run(args: argparse.Namespace, *, after_post: Callable[[str, object], None] | None = None) -> int:
    """Run the parsed subcommand; ``after_post(id, posted object)`` runs after a post is written.
    A config that cannot be read or a directory that cannot be listed is one line and exit 2."""
    from panescope.config import ConfigError
    try:
        return _run(args, after_post)
    except ConfigError as e:
        print(f"decide: {e}", file=sys.stderr)
    except OSError as e:
        print(f"decide: {e.filename or args.dir or 'decisions'}: {e.strerror or e}", file=sys.stderr)
    return 2


def _run(args: argparse.Namespace, after_post: Callable[[str, object], None] | None) -> int:
    d = args.dir or decisions_dir()

    if args.decide_cmd == "post":
        try:
            raw = _read_post(args.file)
        except OSError as e:
            print(f"decide: {args.file}: {e.strerror}", file=sys.stderr)
            return 2
        try:
            if len(raw) > schema.MAX_FILE:
                raise Invalid(f"input larger than {schema.MAX_FILE} bytes")
            try:
                obj = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError) as e:
                raise Invalid(f"not JSON: {e}") from None
            did = post(obj, d, getattr(args, "folder", None))
        except Invalid as e:
            print(f"decide: refused: {e}", file=sys.stderr)
            return 2
        except (TypeError, ValueError, KeyError, AttributeError, UnicodeError) as e:  # backstop
            print(f"decide: refused: {type(e).__name__}: {e}", file=sys.stderr)
            return 2
        except OSError as e:
            print(f"decide: {d}: {e.strerror}", file=sys.stderr)
            return 2
        print(did, flush=True)
        if after_post is not None:
            after_post(did, obj)
        return 0

    if args.decide_cmd == "list":
        try:
            if getattr(args, "all", False):
                folder = None
            elif getattr(args, "folder", None) is not None:
                folder = folders.normalize(args.folder, "--folder")
            else:
                folder = folders.current_folder()
        except folders.BadFolder as e:
            print(f"decide: refused: {e}", file=sys.stderr)
            return 2
        items, _ = listing(d, folder)
        if args.open:
            items = [s for s in items if s["status"] == "open"]
        if args.json:
            print(json.dumps(items, ensure_ascii=False, indent=1))
        else:
            for s in items:
                text = (_headline(s).splitlines() or [""])[0][:100]
                where = s["folder"] or "-"
                if s.get("machine"):
                    where = f"{s['machine']}:{where}"  # another machine's folder, never this server's
                print(f"{s['id']}  {s['kind']:<8}  {s['status']:<10}  {text}  {where}")
        return 0

    if args.decide_cmd == "withdraw":
        try:
            withdraw(d, args.id)
        except FileNotFoundError:
            print(f"decide: no decision {args.id}", file=sys.stderr)
            return 2
        except Invalid as e:
            print(f"decide: {args.id}: refused: {e}", file=sys.stderr)
            return 2
        except OSError as e:
            print(f"decide: {args.id}: {e.strerror}", file=sys.stderr)
            return 2
        print(f"withdrawn: {args.id}")
        return 0

    try:
        s = state(d, args.id)
    except FileNotFoundError:
        print(f"decide: no decision {args.id}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 - Invalid, or a backstop for anything a hostile file causes
        print(f"decide: {args.id}: {e}", file=sys.stderr)
        return 2
    print(json.dumps(s, ensure_ascii=False, indent=1) if args.json else _show_text(s))
    if s["status"] == "unverified":
        print(f"decide: answer not verified: {s['problem']}", file=sys.stderr)
        return NOT_VERIFIED
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="panescope decide",
                                 description="Post decisions to the decision page and read the answers.")
    add_arguments(ap)
    return run(ap.parse_args(sys.argv[1:] if argv is None else argv))
