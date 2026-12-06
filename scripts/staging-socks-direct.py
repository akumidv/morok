#!/usr/bin/env python3
"""Wrap this machine's own route in a SOCKS5 endpoint, so a bridge can be pointed at a second network.

    python3 scripts/staging-socks-direct.py --listen 127.0.0.1:<port>

**Why this exists.** The live leg owes one measurement that no second `ssh -D` can give it (design
§15.4): both forwards on this host exit at the *same* public address, so they measure node mechanics on
one path, and the question "is a second node an independent path?" stays open. This machine's default
route is a different network, and a bridge may only ever be handed a SOCKS endpoint — so the local route
is wrapped in one. The SUT still chooses this node through its own router, which is what keeps I1 about
the SUT rather than about the fixture, and nothing measured can tell that this node has no tunnel.

**What it is not.** Not a fallback, not a product, not a thing to run next to a live listener: it
forwards to whatever the client asks for, so reachable from outside loopback it is an open proxy. Only a
loopback bind is accepted, and a second address is a startup error rather than a warning. Like
`scripts/staging-tunnel.sh`, it installs nothing and is meant to die with the run.

Two protocol choices are deliberate and both come from lessons recorded in `docs/measure/`. The pump uses
blocking sockets (`§20` deviation 11 is exactly what non-blocking `sendall` does to a body), and the
address is resolved here, by the node carrying the stream, never by the caller deciding to route.
"""

from __future__ import annotations

import argparse
import contextlib
import socket
import sys
import threading

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
SOCKS_VERSION = 0x05
METHOD_NONE = 0x00
CMD_CONNECT = 0x01
ATYP_IPV4 = 0x01
ATYP_DOMAIN = 0x03
ATYP_IPV6 = 0x04
ATYP_LENGTHS = {ATYP_IPV4: 4, ATYP_IPV6: 16}
REPLY_OK = b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00"
REPLY_REFUSED = b"\x05\x02\x00\x01\x00\x00\x00\x00\x00\x00"
REPLY_UNSUPPORTED = b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00"
HEADER_LEN = 4
PORT_LEN = 2
BUFFER = 65536
CONNECT_TIMEOUT = 10.0
DEFAULT_MAX_CONNS = 64


class ProtocolError(Exception):
    """The client's SOCKS framing was not one this fixture knows how to answer."""


def recv_exact(sock: socket.socket, count: int) -> bytes:
    """Read exactly `count` bytes, or raise: a SOCKS header is not a prefix to guess at."""
    chunks = bytearray()
    while len(chunks) < count:
        got = sock.recv(count - len(chunks))
        if not got:
            raise ProtocolError(f"peer closed after {len(chunks)} of {count} bytes")
        chunks += got
    return bytes(chunks)


def read_greeting(sock: socket.socket) -> None:
    """Answer the method selection. No method is offered, because no method is implemented."""
    version, methods = recv_exact(sock, 2)
    if version != SOCKS_VERSION:
        raise ProtocolError(f"unknown SOCKS version {version}")
    names = recv_exact(sock, methods)
    if METHOD_NONE not in names:
        raise ProtocolError("client offered no unauthenticated method")
    sock.sendall(bytes([SOCKS_VERSION, METHOD_NONE]))


def read_request(sock: socket.socket) -> tuple[str, int]:
    """Read a CONNECT request and return the destination the node must reach.

    Anything else is answered rather than silently proxied: a fixture that ignored `CMD` would report
    measurements of a stream that the client never asked for.
    """
    version, command, reserved, atyp = recv_exact(sock, HEADER_LEN)
    if version != SOCKS_VERSION or reserved != 0:
        raise ProtocolError(f"malformed request header {version:#04x} {reserved:#04x}")
    if atyp == ATYP_DOMAIN:
        (length,) = recv_exact(sock, 1)
        host = recv_exact(sock, length).decode("ascii", "replace")
    elif atyp in ATYP_LENGTHS:
        raw = recv_exact(sock, ATYP_LENGTHS[atyp])
        family = socket.AF_INET if atyp == ATYP_IPV4 else socket.AF_INET6
        host = socket.inet_ntop(family, raw)
    else:
        raise ProtocolError(f"unknown ATYP {atyp}")
    port = int.from_bytes(recv_exact(sock, PORT_LEN), "big")
    if command != CMD_CONNECT:
        raise ProtocolError(f"only CONNECT is forwarded, not CMD {command:#04x}")
    return host, port


def pump(src: socket.socket, dst: socket.socket) -> None:
    """Copy until the source ends, then half-close the destination so the peer sees FIN, not a reset."""
    with contextlib.suppress(OSError):
        while chunk := src.recv(BUFFER):
            dst.sendall(chunk)
    with contextlib.suppress(OSError):
        dst.shutdown(socket.SHUT_WR)


def serve(client: socket.socket, upstream: socket.socket) -> None:
    """Splice one tunnel both ways on blocking sockets."""
    threads = [
        threading.Thread(target=pump, args=(client, upstream), daemon=True),
        threading.Thread(target=pump, args=(upstream, client), daemon=True),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def handle(client: socket.socket, slots: threading.Semaphore) -> None:
    """Run one client from greeting to close; a refused tunnel is an answer, never a silent drop."""
    upstream = None
    try:
        with slots:
            read_greeting(client)
            host, port = read_request(client)
            upstream = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
            client.sendall(REPLY_OK)
            serve(client, upstream)
    except ProtocolError:
        with contextlib.suppress(OSError):
            client.sendall(REPLY_UNSUPPORTED)
    except OSError:
        with contextlib.suppress(OSError):
            client.sendall(REPLY_REFUSED)
    finally:
        for sock in (upstream, client):
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.close()


def listen(address: str, max_conns: int) -> None:
    """Accept until killed. Nothing is logged: a fixture that printed destinations would be the leak."""
    host, _, raw_port = address.rpartition(":")
    if host not in LOOPBACK_HOSTS:
        raise SystemExit(f"error: refusing to bind {address}; only {sorted(LOOPBACK_HOSTS)} are allowed")
    listener = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind((host, int(raw_port)))
    except OSError as exc:
        raise SystemExit(f"error: cannot bind {address}: {exc}") from exc
    listener.listen(max_conns)
    slots = threading.Semaphore(max_conns)
    print(f"direct-egress SOCKS5 endpoint on {address} (up to {max_conns} tunnels)", flush=True)
    while True:
        client, _ = listener.accept()
        threading.Thread(target=handle, args=(client, slots), daemon=True).start()


def parse(argv: list[str]) -> argparse.Namespace:
    """Parse the two knobs this fixture has."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--listen", default="127.0.0.1:0", metavar="HOST:PORT",
                        help="loopback address to bind; anything else is a startup error")
    parser.add_argument("--max-conns", type=int, default=DEFAULT_MAX_CONNS,
                        help=f"concurrent tunnels, then refusals (default {DEFAULT_MAX_CONNS})")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    listen(args.listen, args.max_conns)
    return 0


if __name__ == "__main__":
    sys.exit(main())
