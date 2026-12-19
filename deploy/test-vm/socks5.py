"""Test harness only (P36): a SOCKS5 relay inside the test VM.

    python3 /opt/harness/socks5.py [--listen-port 1080]

The panel binds the guest's 127.0.0.1:8765 and checks Origin, so the browser must load
http://127.0.0.1:8765 (proxy mode) or https://localhost:8765 (standalone, P45) *as seen
from inside the guest*. run.sh runs it as root in a transient unit; the VM's user-mode network
forwards it to the host's 127.0.0.1 only, on the run's own relay port. check.py and check_standalone.py point Chrome at
it (loopback not bypassed). The relay only connects to the guest's 127.0.0.1:8765, asked for as
127.0.0.1 or localhost; anything else is refused. No auth, no UDP, no BIND.
Stdlib only (the guest's python3). One line per connection on stdout.

The two-machine run (two.sh) starts it on the hub with `--name hub.test --target 192.168.77.1`: then
it also takes hub.test:8765 and connects every request to that address's port 8765 (the hub binds its
own address, not loopback); still nothing else.
"""
import argparse
import asyncio
import ipaddress
import socket

TARGET = ("127.0.0.1", 8765)
NAMES = {("127.0.0.1", 8765), ("localhost", 8765)}


async def pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    try:
        while data := await r.read(65536):
            w.write(data)
            await w.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        try:
            w.close()
        except Exception:
            pass


async def handle(cr: asyncio.StreamReader, cw: asyncio.StreamWriter) -> None:
    try:
        ver, n = await cr.readexactly(2)
        methods = await cr.readexactly(n)
        if ver != 5 or 0 not in methods:
            cw.write(b"\x05\xff")
            return
        cw.write(b"\x05\x00")
        ver, cmd, _, atyp = await cr.readexactly(4)
        if atyp == 1:
            host = socket.inet_ntoa(await cr.readexactly(4))
        elif atyp == 3:
            host = (await cr.readexactly((await cr.readexactly(1))[0])).decode("ascii", "replace")
        elif atyp == 4:
            host = str(ipaddress.IPv6Address(await cr.readexactly(16)))
        else:
            host = "?"
        port = int.from_bytes(await cr.readexactly(2), "big")
        if cmd != 1 or (host, port) not in NAMES:
            print(f"refused {host}:{port} cmd={cmd}", flush=True)
            cw.write(b"\x05\x02\x00\x01" + bytes(6))  # not allowed by ruleset
            return
        ur, uw = await asyncio.open_connection(*TARGET)
        cw.write(b"\x05\x00\x00\x01" + bytes(6))
        await cw.drain()
        print(f"relay {host}:{port}", flush=True)
        await asyncio.gather(pipe(cr, uw), pipe(ur, cw))
    except (asyncio.IncompleteReadError, ConnectionError, OSError) as e:
        print(f"error {e!r}", flush=True)
    finally:
        try:
            cw.close()
        except Exception:
            pass


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen-port", type=int, default=1080)
    ap.add_argument("--name", help="one more host name taken on port 8765 (two.sh: hub.test)")
    ap.add_argument("--target", help="the address connected to, port 8765 (default 127.0.0.1)")
    a = ap.parse_args()
    global TARGET
    if a.name:
        NAMES.add((a.name, 8765))
    if a.target:
        TARGET = (str(ipaddress.ip_address(a.target)), 8765)
    # 0.0.0.0 inside the guest; the VM forwards only the host's 127.0.0.1:<the run's relay port> to it.
    srv = await asyncio.start_server(handle, "0.0.0.0", a.listen_port)
    async with srv:
        await srv.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
