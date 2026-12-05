#!/usr/bin/env python3
"""HTTP CONNECT -> SOCKS5 bridge, standard library only: the **1x baseline**.

This is the behavior contract the Rust rewrite is measured against
(docs/design/initial-design.md §2). It is a port of the deployed reference implementation
kept faithful on purpose, including the shape that motivates the rewrite: one OS thread per
connection, a GIL-bound accept loop, and a per-upstream 15 s connect timeout. Do not
"optimize" this file: a baseline that improved stops being a baseline.

Two things were deliberately not carried over, both for repository-hygiene reasons
(AGENTS.md §1), neither affecting throughput:

  * the deployment's default listen/upstream ports and its hardcoded probe target are gone;
    every address here is an argument, and ``--listen``/``--socks`` are required;
  * the per-attempt stderr line that named the connection destination is gone -- the rewrite
    forbids logging destinations (I4). Everything the reference logged is still counted and
    visible in the ``/_bridge/status`` JSON.

Known reference limitations, preserved so the comparison is honest (the Rust design closes
each one; see docs/design/initial-design.md §17):

  * an IPv6 literal target is sent as a DOMAINNAME (``ATYP=3``) because only ``inet_aton``
    is tried, so the far side resolves ``::1`` as a hostname;
  * the status path is matched as a substring of the request target, so any URL containing
    ``/_bridge/status`` answers with the egress inventory;
  * the upstream identity used by ``--strategy hash`` is ``host:port``, so renaming or
    renumbering an egress re-shuffles every destination.

    refbridge.py --listen 127.0.0.1:8080 --socks 127.0.0.1:1080
    refbridge.py --listen 127.0.0.1:8080 --socks 127.0.0.1:1080,127.0.0.1:1081 \
                 --strategy fifo --max-conns 256 --probe 127.0.0.1:9 --probe-interval 20
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import random
import select
import socket
import struct
import sys
import threading
import time

MAX_CHUNK = 65536
MAX_HEADER_BYTES = 65536
IDLE_TIMEOUT = 3600.0     # TCP keepalive below catches dead peers sooner than a short idle
MAX_CONNS = 512           # one thread per connection, so this is the ceiling on live tunnels
KEEPIDLE, KEEPINTVL, KEEPCNT = 30, 10, 3
MAX_FAILS = 1             # consecutive failures that mark an egress dead
FAIL_TIMEOUT = 60.0       # seconds a marked egress sits out of the primary order
CONNECT_TIMEOUT = 15.0    # per attempt -- the reference has no shared budget (design §6.2)
PROBE_TIMEOUT = 8.0
REQUEST_TIMEOUT = 20.0
BACKLOG = 128
ALLOW_PORTS: set[int] = set()   # empty = unrestricted; filled from --allow-port

_SOCKS_ERR = {1: "general failure", 2: "connection not allowed", 3: "network unreachable",
              4: "host unreachable", 5: "connection refused", 6: "TTL expired",
              7: "command not supported", 8: "address type not supported"}

# RFC 1928 wire constants, named so the codec reads as protocol and not as numerology.
SOCKS_VERSION = 5
SOCKS_METHOD_NONE = 0
SOCKS_COMMAND_CONNECT = 1
SOCKS_REPLY_SUCCEEDED = 0
ATYP_IPV4 = 1
ATYP_DOMAIN = 3
ATYP_IPV6 = 4
REQUEST_LINE_PARTS = 2
PUMP_DIRECTIONS = 2
DEFAULT_SOCKS_PORT = 1080


def _tune(s: socket.socket) -> None:
    """Not every platform exposes the keepalive knobs; a missing one is not fatal."""
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, val in (("TCP_KEEPIDLE", KEEPIDLE), ("TCP_KEEPINTVL", KEEPINTVL),
                      ("TCP_KEEPCNT", KEEPCNT)):
        opt = getattr(socket, name, None)
        if opt is not None:
            s.setsockopt(socket.IPPROTO_TCP, opt, val)


def split_hostport(authority: str, default_port: int) -> tuple[str, int]:
    """Split a CONNECT authority into host and port.

    ``host:port`` and ``[::1]:443`` are both legal; a bare ``rpartition(":")`` cuts an IPv6
    literal in half.
    """
    if authority.startswith("["):
        host, _, rest = authority[1:].partition("]")
        port = rest.lstrip(":")
        return host, int(port) if port.isdigit() else default_port
    host, sep, port = authority.rpartition(":")
    if sep and port.isdigit():
        return host, int(port)
    return authority, default_port


class Upstream:
    """One SOCKS5 egress: one node = one tunnel endpoint."""

    def __init__(self, host: str, port: int) -> None:
        self.host, self.port = host, port
        self.lock = threading.Lock()
        self.ok = 0
        self.fails = 0
        self.consecutive = 0
        self.down_until = 0.0
        self.last_error = ""
        self.last_ok_ts = 0.0
        self.active = 0

    @property
    def addr(self) -> str:
        """The egress identity as configured -- and, in this baseline, the hash key (design §20)."""
        return f"{self.host}:{self.port}"

    def alive(self, now: float) -> bool:
        """Whether the mark has expired. An expired mark is not a verdict, only a delay."""
        return self.down_until <= now

    def note_ok(self) -> None:
        """Clear every failure state; one success is enough to stop marking this egress dead."""
        with self.lock:
            self.ok += 1
            self.consecutive = 0
            self.down_until = 0.0
            self.last_error = ""
            self.last_ok_ts = time.time()

    def note_fail(self, err: str, max_fails: int, fail_timeout: float) -> None:
        """Record a failure; `max_fails` in a row marks the egress out of service for a while."""
        with self.lock:
            self.fails += 1
            self.consecutive += 1
            self.last_error = err
            if self.consecutive >= max_fails:
                self.down_until = time.time() + fail_timeout

    def snapshot(self, now: float) -> dict:
        """This egress's part of the status document, at the instant the request arrived."""
        with self.lock:
            return {"addr": self.addr, "alive": self.down_until <= now,
                    "down_s": max(0.0, round(self.down_until - now, 1)),
                    "ok": self.ok, "fails": self.fails, "consecutive": self.consecutive,
                    "active": self.active, "last_error": self.last_error,
                    "last_ok": round(self.last_ok_ts, 1) if self.last_ok_ts else None}


class Pool:
    """Selection order. Deterministic, so one destination keeps one egress."""

    def __init__(self, upstreams: list[Upstream], strategy: str, max_fails: int,
                 fail_timeout: float) -> None:
        self.ups = upstreams
        self.strategy = strategy
        self.max_fails = max_fails
        self.fail_timeout = fail_timeout
        self._rr = random.Random()  # noqa: S311 -- `round` shuffles candidate order, no security role
        self._lock = threading.Lock()

    def order(self, target: str) -> list[Upstream]:
        """Live ones first in strategy order, marked ones trailing.

        Marked egresses are never dropped: when all are marked, trying each and taking the
        real SOCKS error beats answering "everything is marked dead" without calling any.
        """
        now = time.time()
        live = [u for u in self.ups if u.alive(now)]
        dead = [u for u in self.ups if not u.alive(now)]
        if self.strategy == "fifo":
            pass                                    # configuration order == priority
        elif self.strategy == "round":
            with self._lock:
                self._rr.shuffle(live)
        else:                                       # hash: one destination, one egress
            live.sort(key=lambda u: hashlib.sha256(f"{target}|{u.addr}".encode()).digest())
        return live + dead

    def failed(self, up: Upstream, err: str) -> None:
        """Apply a failure to an egress under this pool's marking policy."""
        up.note_fail(err, self.max_fails, self.fail_timeout)

    def status(self) -> dict:
        """The pool and every egress in it, as the status endpoint reports them."""
        now = time.time()
        return {"strategy": self.strategy, "max_fails": self.max_fails,
                "fail_timeout": self.fail_timeout,
                "upstreams": [u.snapshot(now) for u in self.ups]}


def _recv_exact(s: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise OSError("socks5: connection closed during handshake")
        buf += chunk
    return buf


def _skip_socks_address(s: socket.socket, atyp: int) -> None:
    """Consume BND.ADDR/BND.PORT, whose length is decided by ATYP and not by the header."""
    if atyp == ATYP_IPV4:
        _recv_exact(s, 4 + 2)
    elif atyp == ATYP_DOMAIN:
        (length,) = _recv_exact(s, 1)
        _recv_exact(s, length + 2)
    elif atyp == ATYP_IPV6:
        _recv_exact(s, 16 + 2)
    else:
        raise OSError(f"socks5: unknown ATYP {atyp}")


def _recv_method_choice(s: socket.socket) -> None:
    head = _recv_exact(s, 2)
    if head[0] != SOCKS_VERSION or head[1] != SOCKS_METHOD_NONE:
        raise OSError(f"socks5: method not accepted {head!r}")


def socks5_connect(socks_host: str, socks_port: int, target_host: str, target_port: int,
                   timeout: float = CONNECT_TIMEOUT) -> socket.socket:
    """Open the tunnel through SOCKS5 (RFC 1928); the far side resolves the name."""
    s = socket.create_connection((socks_host, socks_port), timeout=timeout)
    try:
        _tune(s)
        s.sendall(b"\x05\x01\x00")                      # ver=5, 1 method, no auth
        _recv_method_choice(s)
        # ATYP=3 keeps DNS on the far side; resolving here would leak the name and defeat
        # the proxy. IPv4 literals go as ATYP=1, everything else as a domain (see the
        # IPv6 limitation noted in the module docstring).
        try:
            packed = socket.inet_aton(target_host)
            atyp, addr_b = ATYP_IPV4, packed
        except OSError:
            atyp, addr_b = ATYP_DOMAIN, target_host.encode("idna")
        if atyp == ATYP_IPV4:
            req = b"\x05\x01\x00\x01" + addr_b + struct.pack(">H", target_port)
        else:
            req = (b"\x05\x01\x00\x03" + bytes([len(addr_b)]) + addr_b
                   + struct.pack(">H", target_port))
        s.sendall(req)
        # VER,REP,RSV,ATYP == exactly 4 bytes; BND.ADDR/BND.PORT follow, read per ATYP.
        # Reading 5 consumes the first address byte and then waits for bytes that already
        # arrived -- which is how this bridge hung for the full connect timeout.
        resp = _recv_exact(s, 4)
        if resp[1] != SOCKS_REPLY_SUCCEEDED:
            raise OSError(f"socks5: CONNECT rejected, reply={resp[1]:#x} "
                          f"({_SOCKS_ERR.get(resp[1], '?')})")
        _skip_socks_address(s, resp[3])
        s.settimeout(None)
    except Exception:
        s.close()
        raise
    return s


def pump(a: socket.socket, b: socket.socket, idle_timeout: float = IDLE_TIMEOUT) -> None:
    """Two-way byte pump.

    Nothing is buffered beyond one recv chunk: sendall on a blocking socket is what applies
    backpressure to the fast side.
    """
    pairs = [x for x in (a, b) if x is not None]
    for x in pairs:
        x.setblocking(False)  # noqa: FBT003 -- the stdlib spelling of non-blocking
    # idle_timeout == 0 disables idle closure; a hard 600 s used to break long-lived SDK
    # keep-alive sessions every ten minutes of quiet.
    deadline = idle_timeout or None
    try:
        while len(pairs) == PUMP_DIRECTIONS:
            r, _, _ = select.select(pairs, [], [], deadline)
            if not r:
                return
            for src in r:
                dst = b if src is a else a
                try:
                    data = src.recv(MAX_CHUNK)
                except OSError:
                    return
                if not data:
                    return
                try:
                    dst.sendall(data)
                except OSError:
                    return
    finally:
        for x in pairs:
            with contextlib.suppress(OSError):
                x.shutdown(socket.SHUT_RDWR)
            x.close()


def open_tunnel(pool: Pool, host: str, target_port: int) -> tuple[socket.socket, Upstream]:
    """First egress that works; every error on the way is collected for the 502 body."""
    errors = []
    for up in pool.order(host):
        try:
            s = socks5_connect(up.host, up.port, host, target_port)
        except Exception as exc:                       # noqa: BLE001 -- the reason goes to the client
            pool.failed(up, f"{type(exc).__name__}: {exc}")
            errors.append(f"{up.addr}: {exc}")
            continue                                   # retry before 200, inside this request
        up.note_ok()
        with up.lock:
            up.active += 1
        return s, up
    raise OSError("; ".join(errors) or "no egress configured")


# One request, one linear path: parse, refuse, select, pump. The shape is the deployed
# reference's and is deliberately not factored further (see the frozen-baseline note above).
def handle(conn: socket.socket, pool: Pool, idle_timeout: float = IDLE_TIMEOUT,  # noqa: C901, PLR0911, PLR0912
           status_payload: dict | None = None) -> None:
    """Serve one client connection: the request head, then either a refusal or a tunnel."""
    up: Upstream | None = None
    upstream: socket.socket | None = None
    try:
        _tune(conn)
        conn.settimeout(REQUEST_TIMEOUT)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                return
            buf += chunk
            if len(buf) > MAX_HEADER_BYTES:
                conn.sendall(b"HTTP/1.1 431 Request Header Fields Too Large\r\n\r\n")
                return
        line = buf.split(b"\r\n", 1)[0].decode("latin-1").split()
        if len(line) < REQUEST_LINE_PARTS:
            conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            return
        method, target = line[0].upper(), line[1]
        # The request target arrives either origin-form ("/_bridge/status") or absolute-form
        # ("http://<listen>/_bridge/status"), hence the substring test (see known limits).
        if method in ("GET", "HEAD") and "/_bridge/status" in target:
            body = json.dumps({"bridge": "refbridge", "pid": os.getpid(),
                               **pool.status(), **(status_payload or {})},
                              ensure_ascii=False).encode()
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                         + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                         + body)
            return
        if method != "CONNECT":
            conn.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n"
                         b"Proxy-Authenticate: Basic realm=\"connect-only\"\r\n\r\n")
            return
        host, target_port = split_hostport(target, 443)
        if ALLOW_PORTS and target_port not in ALLOW_PORTS:
            # This bridge is an open tunnel to anything that reaches the listener; the port
            # allow-list is opt-in, and the refusal is loud so the client cannot go direct.
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        try:
            upstream, up = open_tunnel(pool, host, target_port)
        except OSError as exc:
            # The reason may be non-ASCII, and Content-Length counts bytes: encoding it wrong
            # desynchronises the client's parser.
            body = str(exc).encode("utf-8")
            conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain\r\n"
                         + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                         + body)
            return
        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        pump(conn, upstream, idle_timeout)
        upstream = None
    except Exception as exc:                           # noqa: BLE001 -- never kill the worker
        sys.stderr.write(f"refbridge: {type(exc).__name__}: {exc}\n")
    finally:
        if up is not None:
            with up.lock:
                up.active = max(0, up.active - 1)
        for sock in (upstream, conn):
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.close()


def probe_loop(pool: Pool, probe_host: str, probe_port: int, interval: float) -> None:
    """Mark a dead tunnel before the first client request pays for discovering it.

    A bare CONNECT through every egress, with no client involvement.
    """
    while True:
        for up in pool.ups:
            try:
                sock = socks5_connect(up.host, up.port, probe_host, probe_port, timeout=PROBE_TIMEOUT)
            except Exception as exc:                   # noqa: BLE001 -- the probe must not die
                pool.failed(up, f"probe: {exc}")
                continue
            up.note_ok()
            with contextlib.suppress(OSError):
                sock.close()
        time.sleep(interval)


def parse_upstreams(values: list[str]) -> list[Upstream]:
    """Collect the configured egresses; ``--socks`` repeats and also understands commas."""
    out: list[Upstream] = []
    for value in values:
        for entry in value.split(","):
            text = entry.strip()
            if not text:
                continue
            host, port = split_hostport(text, DEFAULT_SOCKS_PORT)
            upstream = Upstream(host, port)
            if upstream.addr not in [u.addr for u in out]:
                out.append(upstream)
    return out


def require_explicit_listen(text: str) -> tuple[str, int]:
    """Refuse to infer a bind address.

    The reference took a bare ``:port`` to mean loopback; the rewrite forbids inferring a bind
    (I5), and measure.py always passes both parts.
    """
    host, sep, port = text.rpartition(":")
    if not sep or not host or not port.isdigit():
        raise SystemExit(f"error: --listen {text!r}: expected host:port with an explicit host")
    return host, int(port)


def main() -> int:  # noqa: PLR0915 -- the deployed argument surface, kept one-to-one
    """Parse the command line, bind, and serve until interrupted."""
    ap = argparse.ArgumentParser(description="reference HTTP CONNECT -> SOCKS5 bridge (bench baseline)")
    ap.add_argument("--listen", required=True, help="host:port to serve; no default on purpose")
    ap.add_argument("--socks", action="append", default=None,
                    help="SOCKS5 egress; repeatable, commas allowed. Defaults to $SOCKS_UPSTREAM.")
    ap.add_argument("--strategy", choices=("hash", "fifo", "round"),
                    default=os.environ.get("BRIDGE_STRATEGY", "hash"))
    ap.add_argument("--max-fails", type=int, default=MAX_FAILS)
    ap.add_argument("--fail-timeout", type=float, default=FAIL_TIMEOUT)
    ap.add_argument("--probe", default=os.environ.get("BRIDGE_PROBE", ""), metavar="host:port",
                    help="liveness target probed through each egress; empty disables it")
    ap.add_argument("--probe-interval", type=float, default=20.0)
    ap.add_argument("--idle-timeout", type=float, default=IDLE_TIMEOUT)
    ap.add_argument("--max-conns", type=int, default=MAX_CONNS)
    ap.add_argument("--allow-port", action="append", default=[], metavar="N")
    args = ap.parse_args()

    # default=None above is load-bearing: with action="append", argparse appends into the
    # default list, so an explicit second egress would silently pile onto one taken from the
    # environment.
    socks_values = args.socks or [os.environ.get("SOCKS_UPSTREAM", "")]
    socks_values = [value for value in socks_values if value.strip()]
    ups = parse_upstreams(socks_values)
    if not ups:
        sys.stderr.write("refbridge: no --socks egress, nothing to proxy through\n")
        return 2
    ALLOW_PORTS.update(int(p) for p in args.allow_port)

    pool = Pool(ups, args.strategy, args.max_fails, args.fail_timeout)
    listen_host, listen_port = require_explicit_listen(args.listen)
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((listen_host, listen_port))
    server.listen(BACKLOG)
    status_payload = {"listen": f"{listen_host}:{listen_port}", "started": round(time.time(), 1),
                      "idle_timeout": args.idle_timeout, "max_conns": args.max_conns,
                      "allow_ports": sorted(ALLOW_PORTS) or "all"}
    slots = threading.Semaphore(args.max_conns)
    sys.stderr.write(
        f"refbridge: http-connect on {listen_host}:{listen_port} -> socks5 "
        f"[{', '.join(u.addr for u in ups)}] strategy={args.strategy} "
        f"(idle={args.idle_timeout:g}s max={args.max_conns} "
        f"ports={'all' if not ALLOW_PORTS else sorted(ALLOW_PORTS)})\n")
    if args.probe:
        probe_host, probe_port = split_hostport(args.probe, 443)
        threading.Thread(target=probe_loop, args=(pool, probe_host, probe_port,
                                                  args.probe_interval), daemon=True).start()

    def worker(conn: socket.socket) -> None:
        try:
            handle(conn, pool, args.idle_timeout, status_payload)
        finally:
            slots.release()

    try:
        while True:
            conn, _ = server.accept()
            if not slots.acquire(blocking=False):
                with contextlib.suppress(OSError):
                    conn.sendall(b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 5\r\n"
                                 b"Content-Length: 0\r\n\r\n")
                conn.close()
                continue
            threading.Thread(target=worker, args=(conn,), daemon=True).start()
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
