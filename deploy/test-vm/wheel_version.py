"""Test harness only (two.sh): a copy of a built wheel that reports another version.

    python3 deploy/test-vm/wheel_version.py WHEEL OUT_DIR VERSION    prints the new wheel's path

The version has one source, ``panescope/__init__.py`` (P29); the copy changes it there, in the
dist-info folder's name and in ``METADATA``, and writes ``RECORD`` again with the new hashes, so pip
installs it as a release of that version. Nothing else in the wheel changes. Stdlib only.
"""
import base64
import hashlib
import pathlib
import re
import sys
import zipfile


def digest(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def rewrite(src: pathlib.Path, out_dir: pathlib.Path, version: str) -> pathlib.Path:
    m = re.fullmatch(r"panescope-([^-]+)-py3-none-any\.whl", src.name)
    if not m:
        raise SystemExit(f"wheel_version.py: not a panescope wheel: {src.name}")
    old = m.group(1)
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or version == old:
        raise SystemExit(f"wheel_version.py: want a plain X.Y.Z other than {old}, got {version!r}")
    old_info, new_info = f"panescope-{old}.dist-info/", f"panescope-{version}.dist-info/"
    dst = out_dir / f"panescope-{version}-py3-none-any.whl"
    files: list[tuple[str, bytes]] = []
    with zipfile.ZipFile(src) as z:
        for info in z.infolist():
            name, data = info.filename, z.read(info)
            if name.startswith(old_info):
                name = new_info + name[len(old_info):]
            if name == "panescope/__init__.py":
                data, n = re.subn(rb'^__version__ = "[^"]*"$', f'__version__ = "{version}"'.encode(), data,
                                  flags=re.M)
                if n != 1:
                    raise SystemExit("wheel_version.py: no single __version__ line in panescope/__init__.py")
            elif name == new_info + "METADATA":
                data, n = re.subn(rb"^Version: .*$", f"Version: {version}".encode(), data, count=1, flags=re.M)
                if n != 1:
                    raise SystemExit("wheel_version.py: no Version line in METADATA")
            if name != new_info + "RECORD":
                files.append((name, data))
    record = "".join(f"{n},{digest(d)},{len(d)}\n" for n, d in files) + f"{new_info}RECORD,,\n"
    files.append((new_info + "RECORD", record.encode()))
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as z:
        for n, d in files:
            z.writestr(n, d)
    return dst


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    print(rewrite(pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3]))
