#!/usr/bin/env python3
"""HTTP CONNECT -> SOCKS5 bridge, standard library only.

Two roles, one file (design §27.2): this is the bridge the operator runs in production, and it is
`pyproto/` — the executable reading of this repository's contract that the Rust port is checked
against. It was relocated here from the operator's deployed bridge rather than written anew; P1 of
§27 is that move plus the corrections, not a second implementation.

Why an HTTP proxy and not just another port. `ssh -D` speaks SOCKS5 only, and SOCKS is not
universally understood by the clients this contour serves: a Bun-based CLI and a plain Node process
both ignore a `socks5://` proxy variable *silently* and dial the host directly, which is the one
outcome this contour exists to prevent. Every runtime does honour an HTTP proxy with `CONNECT`, so
the bridge listens for HTTP on loopback and turns `CONNECT` into SOCKS5 towards the tunnels.

Like any HTTP proxy it terminates nothing: it does not parse or observe TLS, it only tunnels bytes
after answering `200` (I3). It logs its own errors and nothing about the traffic (I4).

No address is baked in here (§1, I5): `--listen` is mandatory and its host part is mandatory,
`--socks` comes from the flag or from `SOCKS_UPSTREAM`, and liveness probing is off unless a target
is given.

    socks2http.py --listen <host>:<port> --socks [<host>:<port>[,…]] [--socks …]
                  [--strategy hash|fifo|round] [--max-fails 1] [--fail-timeout 60]
                  [--probe <host:port> --probe-interval 20]   # off by default: a periodic CONNECT
                        # from a datacentre address costs the exit IP its reputation, and a dead
                        # node is marked by the first client attempt anyway (--max-fails), with the
                        # retry taken inside that same request

Several egresses. `--socks` repeats, and accepts commas inside one value. Selection: `hash` (the
default) pins a destination to one egress, so a provider sees one source address across a whole
session; `fifo` takes them strictly in configuration order, so the first live one is always the
primary; `round` rotates, which rotates the source address too and is wrong wherever identity is
stable.

Failover without casualties. Retrying happens INSIDE the client's request, before `200` is sent
(I7): the client pays tens of milliseconds, not an error. When no egress can be reached the answer
is `502` with a reason per egress — falling back to a direct connection silently would be worse,
because the provider would see a different address and nobody would notice.

    GET /_bridge/status  -> JSON per egress (alive/dead, counters, last error)

Loopback only: the status document holds no secrets, but it does show where your traffic goes.
"""
from __future__ import annotations

import argparse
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
IDLE_TIMEOUT = 3600.0     # the real reaper: the TCP keepalive below catches dead peers sooner
REQUEST_TIMEOUT = 20.0    # reading the client's header block, before anything is dialed
MAX_CONNS = 512           # one thread per connection — the ceiling on live tunnels
KEEPIDLE, KEEPINTVL, KEEPCNT = 30, 10, 3
MAX_FAILS = 1             # consecutive failures that mark an egress dead
FAIL_TIMEOUT = 60.0       # seconds a dead egress stays out of selection
ALLOW_PORTS: set[int] = set()   # empty = unrestricted; filled from --allow-port

# A stream whose first octet cannot begin a method is not HTTP, and saying so is the whole point
# of this table (§8). The keys are the fixed local reasons; the values go to the client, so they
# name the fix rather than the symptom. Every method this front serves starts with an ASCII
# letter, as does every entry of the IANA method registry, so no TLS parsing is involved: one
# octet decides, and the bytes behind it are never read or logged (a ClientHello carries the
# destination name in cleartext SNI — I4).
NOT_HTTP: dict[str, str] = {
    "tls-on-cleartext-listener":
        "this listener is a cleartext HTTP CONNECT proxy, not a TLS one: write the proxy URL "
        "with http://, not https://",
    "socks-on-http-listener":
        "this listener speaks HTTP CONNECT, not SOCKS5: point a socks5:// client at the SOCKS "
        "port of the tunnel, or use this port with an http:// proxy URL",
    "not-http":
        "the first bytes of this connection are not an HTTP request; this listener serves "
        "cleartext HTTP CONNECT through a proxy URL written with http://",
}
# Leading blank lines and spaces stay for the header parser: rejecting them here would be a
# stricter client contract than the program had before.
_OCTET_MAY_BE_HTTP = (0x09, 0x0A, 0x0D, 0x20)


def classify_first_octet(first: int) -> str:
    """The fixed reason for a first octet that cannot begin a method."""
    if first in (0x16, 0x80):        # TLS record header (handshake) / legacy SSLv2-compatible hello
        return "tls-on-cleartext-listener"
    if first == 0x05:                # SOCKS5 greeting version byte
        return "socks-on-http-listener"
    return "not-http"


class Counters:
    """The bridge's own counters, as they appear in the status document. One thread per
    connection, so the increments live behind a lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.not_http = 0

    def note_non_http(self) -> None:
        with self._lock:
            self.not_http += 1

    def snapshot(self) -> dict:
        with self._lock:
            return {"not_http": self.not_http}


def _tune(s: socket.socket) -> None:
    """The TCP_KEEP* options are not all present everywhere, hence getattr; missing ones
    are not fatal."""
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, val in (("TCP_KEEPIDLE", KEEPIDLE), ("TCP_KEEPINTVL", KEEPINTVL),
                      ("TCP_KEEPCNT", KEEPCNT)):
        opt = getattr(socket, name, None)
        if opt is not None:
            s.setsockopt(socket.IPPROTO_TCP, opt, val)


def split_hostport(authority: str, default_port: int) -> tuple[str, int]:
    """A CONNECT authority is either `host:port` or `[::1]:443`; a bare rpartition(":")
    cuts an IPv6 literal in half."""
    if authority.startswith("["):
        host, _, rest = authority[1:].partition("]")
        port = rest.lstrip(":")
        return host, int(port) if port.isdigit() else default_port
    host, sep, port = authority.rpartition(":")
    if sep and port.isdigit():
        return host, int(port)
    return authority, default_port


class Upstream:
    """One SOCKS5 egress (one node = one `ssh -D` on one server)."""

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
        return f"{self.host}:{self.port}"

    def alive(self, now: float) -> bool:
        return self.down_until <= now

    def note_ok(self) -> None:
        with self.lock:
            self.ok += 1
            self.consecutive = 0
            self.down_until = 0.0
            self.last_error = ""
            self.last_ok_ts = time.time()

    def note_fail(self, err: str, max_fails: int, fail_timeout: float) -> None:
        with self.lock:
            self.fails += 1
            self.consecutive += 1
            self.last_error = err
            if self.consecutive >= max_fails:
                self.down_until = time.time() + fail_timeout

    def snapshot(self, now: float) -> dict:
        with self.lock:
            return {"addr": self.addr, "alive": self.down_until <= now,
                    "down_s": max(0.0, round(self.down_until - now, 1)),
                    "ok": self.ok, "fails": self.fails, "consecutive": self.consecutive,
                    "active": self.active, "last_error": self.last_error,
                    "last_ok": round(self.last_ok_ts, 1) if self.last_ok_ts else None}


class Pool:
    """Choosing an egress out of the set. The order is deterministic so that a provider
    sees one source address."""

    def __init__(self, upstreams: list[Upstream], strategy: str, max_fails: int,
                 fail_timeout: float) -> None:
        self.ups = upstreams
        self.strategy = strategy
        self.max_fails = max_fails
        self.fail_timeout = fail_timeout
        self._rr = random.Random()
        self._lock = threading.Lock()

    def order(self, target: str) -> list[Upstream]:
        """Live egresses in strategy order, dead ones tailing.

        Dead ones are not dropped: when every egress is marked, trying one and getting a real
        SOCKS error is more honest than answering "all egresses are marked dead" having called
        none of them.
        """
        now = time.time()
        live = [u for u in self.ups if u.alive(now)]
        dead = [u for u in self.ups if not u.alive(now)]
        if self.strategy == "fifo":
            pass                                    # configuration order = priority
        elif self.strategy == "round":
            self._lock.acquire()
            try:
                self._rr.shuffle(live)
            finally:
                self._lock.release()
        else:                                       # hash: one destination host = one egress
            live.sort(key=lambda u: hashlib.sha256(f"{target}|{u.addr}".encode()).digest())
        return live + dead

    def failed(self, up: Upstream, err: str) -> None:
        up.note_fail(err, self.max_fails, self.fail_timeout)

    def status(self) -> dict:
        now = time.time()
        return {"strategy": self.strategy, "max_fails": self.max_fails,
                "fail_timeout": self.fail_timeout,
                "upstreams": [u.snapshot(now) for u in self.ups]}


def socks5_connect(socks_host: str, socks_port: int, target_host: str, target_port: int,
                   timeout: float = 15.0) -> socket.socket:
    """Open a tunnel through SOCKS5 (RFC 1928); the name is resolved by the far side."""
    s = socket.create_connection((socks_host, socks_port), timeout=timeout)
    try:
        _tune(s)
        s.sendall(b"\x05\x01\x00")                      # ver=5, 1 method, none
        head = _recv_exact(s, 2)
        if head[0] != 5 or head[1] != 0:
            raise OSError(f"socks5: method not accepted {head!r}")
        # ATYP=3 (domain) sends DNS to the remote host — otherwise the proxy loses its point.
        # IPv4 literals go out as ATYP=1, everything else as a domain.
        try:
            packed = socket.inet_aton(target_host)
            atyp, addr_b = 1, packed
        except OSError:
            atyp, addr_b = 3, target_host.encode("idna")
        if atyp == 1:
            req = b"\x05\x01\x00\x01" + addr_b + struct.pack(">H", target_port)
        else:
            req = b"\x05\x01\x00\x03" + bytes([len(addr_b)]) + addr_b + struct.pack(">H", target_port)
        s.sendall(req)
        # VER,REP,RSV,ATYP is exactly 4 bytes; BND.ADDR/BND.PORT are read according to ATYP.
        # Reading 5 consumes the first address byte and then waits for data that has already been
        # taken — that is the historical 15-second stall, on a reply sshd sends in 10 bytes.
        resp = _recv_exact(s, 4)
        if resp[1] != 0:
            raise OSError(f"socks5: CONNECT refused, reply={resp[1]:#x} ({_SOCKS_ERR.get(resp[1], '?')})")
        _skip_socks_address(s, resp[3])
        s.settimeout(None)
        return s
    except Exception:
        s.close()
        raise


_SOCKS_ERR = {1: "general failure", 2: "connection not allowed", 3: "network unreachable",
              4: "host unreachable", 5: "connection refused", 6: "TTL expired",
              7: "command not supported", 8: "address type not supported"}


def _recv_exact(s: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise OSError("socks5: connection closed during handshake")
        buf += chunk
    return buf


def _skip_socks_address(s: socket.socket, atyp: int) -> None:
    if atyp == 1:
        _recv_exact(s, 4 + 2)
    elif atyp == 3:
        (ln,) = _recv_exact(s, 1)
        _recv_exact(s, ln + 2)
    elif atyp == 4:
        _recv_exact(s, 16 + 2)
    else:
        raise OSError(f"socks5: unknown ATYP {atyp}")


def pump(a: socket.socket, b: socket.socket, idle_timeout: float = IDLE_TIMEOUT) -> None:
    """Two-way byte transfer. Nothing is buffered beyond one recv chunk: sendall on a blocking
    socket is what applies backpressure to the faster side."""
    pairs = [x for x in (a, b) if x is not None]
    for x in pairs:
        x.setblocking(False)  # noqa: FBT003 -- the stdlib spelling of non-blocking
    # idle_timeout == 0 disables idle closure; a hard 600 s used to break long-lived SDK
    # keep-alive every ten minutes of idleness.
    deadline = idle_timeout or None
    try:
        while len(pairs) == 2:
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
            try:
                x.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            x.close()


def open_tunnel(pool: Pool, host: str, target_port: int) -> tuple[socket.socket, Upstream]:
    """The first egress that works; the errors of every one tried are collected for the answer."""
    errors = []
    for up in pool.order(host):
        try:
            s = socks5_connect(up.host, up.port, host, target_port)
        except Exception as exc:                       # noqa: BLE001 -- the reason goes into the 502
            pool.failed(up, f"{type(exc).__name__}: {exc}")
            sys.stderr.write(f"socks2http: {up.addr} -> {target_port}: {exc}\n")
            errors.append(f"{up.addr}: {exc}")
            continue                                   # retry before 200, inside this request
        up.note_ok()
        with up.lock:
            up.active += 1
        return s, up
    raise OSError("; ".join(errors) or "no egress configured")


def handle(conn: socket.socket, pool: Pool, idle_timeout: float = IDLE_TIMEOUT,
           status_payload: dict | None = None, counters: Counters | None = None) -> None:
    up: Upstream | None = None
    upstream: socket.socket | None = None
    try:
        _tune(conn)
        conn.settimeout(REQUEST_TIMEOUT)
        # Classify before parsing. A client whose proxy URL says https:// opens TLS on this port,
        # and a handshake contains no empty line for the loop below to stop on: the reference read
        # that as a slow client, waited out REQUEST_TIMEOUT and closed with no answer at all, which
        # the client reports as a broken tunnel and the operator goes to debug ssh (§8).
        buf = conn.recv(4096)
        if not buf:
            return
        if not buf[:1].isalpha() and buf[0] not in _OCTET_MAY_BE_HTTP:
            reason = classify_first_octet(buf[0])
            if counters is not None:
                counters.note_non_http()
            sys.stderr.write(f"socks2http: {reason} (first octet {buf[0]:#04x})\n")
            body = NOT_HTTP[reason].encode()
            conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Type: text/plain\r\n"
                         + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                         + body)
            return
        while b"\r\n\r\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                return
            buf += chunk
            if len(buf) > 65536:
                conn.sendall(b"HTTP/1.1 431 Request Header Fields Too Large\r\n\r\n")
                return
        line = buf.split(b"\r\n", 1)[0].decode("latin-1").split()
        if len(line) < 2:
            conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            return
        method, target = line[0].upper(), line[1]
        # The request line is either origin-form ("/_bridge/status") or absolute-form
        # ("http://<listen>/_bridge/status"), so this matches on a substring.
        if method in ("GET", "HEAD") and "/_bridge/status" in target:
            doc = {"bridge": "socks2http", "pid": os.getpid(), **pool.status(),
                   **(status_payload or {})}
            if counters is not None:
                doc["connections"] = counters.snapshot()
            body = json.dumps(doc, ensure_ascii=False).encode()
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                         + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                         + body)
            return
        if method != "CONNECT":
            # An absolute URI (plain HTTP through a proxy) never arrives here: provider APIs go
            # over CONNECT. Refuse loudly rather than as a silent error.
            conn.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n"
                         b"Proxy-Authenticate: Basic realm=\"connect-only\"\r\n\r\n")
            return
        host, target_port = split_hostport(target, 443)
        if ALLOW_PORTS and target_port not in ALLOW_PORTS:
            # The bridge is an open tunnel for anything that reaches loopback. Limiting ports is
            # on request: 403 is loud, so the client does not go direct instead.
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        try:
            upstream, up = open_tunnel(pool, host, target_port)
        except OSError as exc:
            # The error text may be non-ASCII, and Content-Length must count BYTES, or the client
            # desynchronises on the stream.
            body = str(exc).encode("utf-8")
            conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain\r\n"
                         + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                         + body)
            return
        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        pump(conn, upstream, idle_timeout)
        upstream = None
    except Exception as exc:                           # noqa: BLE001 -- never drop the worker
        sys.stderr.write(f"socks2http: {exc}\n")
    finally:
        if up is not None:
            with up.lock:
                up.active = max(0, up.active - 1)
        if upstream is not None:
            try:
                upstream.close()
            except OSError:
                pass
        try:
            conn.close()
        except OSError:
            pass


def probe_loop(pool: Pool, probe_host: str, probe_port: int, interval: float) -> None:
    """Active liveness check: a bare CONNECT through each egress, no HTTP request.

    It exists so a dead tunnel is marked BEFORE the first client request — otherwise that first
    request pays the switch-over in added latency.
    """
    while True:
        for up in pool.ups:
            try:
                s = socks5_connect(up.host, up.port, probe_host, probe_port, timeout=8.0)
            except Exception as exc:                   # noqa: BLE001 -- the probe must not die
                pool.failed(up, f"probe: {exc}")
                continue
            up.note_ok()
            try:
                s.close()
            except OSError:
                pass
        time.sleep(interval)


def parse_upstreams(values: list[str]) -> list[Upstream]:
    """--socks repeats, and understands commas inside one value."""
    out: list[Upstream] = []
    for value in values:
        for item in value.split(","):
            item = item.strip()
            if not item:
                continue
            host, port = split_hostport(item, 1080)
            up = Upstream(host, port)
            if up.addr not in [u.addr for u in out]:
                out.append(up)
    return out


def parse_listen(value: str) -> tuple[str, int]:
    """I5: the host part is mandatory and there is no default bind. A value that gives only a port
    names no host, so it is a startup error, not an address to guess at."""
    host, sep, port = value.rpartition(":")
    if not sep or not host or not port.isdigit():
        sys.stderr.write(f"socks2http: --listen {value!r}: give an explicit host and port, "
                         f"as <host>:<port>; no bind address is inferred\n")
        raise SystemExit(2)
    return host, int(port)


def main() -> int:
    ap = argparse.ArgumentParser(description="HTTP CONNECT -> SOCKS5 bridge (see module docstring)")
    ap.add_argument("--listen", default=os.environ.get("BRIDGE_LISTEN", ""),
                    metavar="<host>:<port>",
                    help="address to serve; mandatory, host part included, nothing is inferred")
    ap.add_argument("--socks", action="append", default=None,
                    help="SOCKS5 egress; repeatable, or comma-separated in one value. Without the "
                         "flag the value comes from SOCKS_UPSTREAM (commas there too)")
    ap.add_argument("--strategy", choices=("hash", "fifo", "round"),
                    default=os.environ.get("BRIDGE_STRATEGY", "hash"))
    ap.add_argument("--max-fails", type=int, default=MAX_FAILS)
    ap.add_argument("--fail-timeout", type=float, default=FAIL_TIMEOUT,
                    help="seconds a dead egress stays out of selection")
    ap.add_argument("--probe", default=os.environ.get("BRIDGE_PROBE", ""),
                    metavar="<host>:<port>", help="active liveness target; empty means disabled")
    ap.add_argument("--probe-interval", type=float, default=20.0)
    ap.add_argument("--idle-timeout", type=float, default=IDLE_TIMEOUT,
                    help="close a tunnel after N idle seconds, 0 = never (default %(default)s)")
    ap.add_argument("--max-conns", type=int, default=MAX_CONNS,
                    help="ceiling on simultaneous tunnels, above it 503 (default %(default)s)")
    ap.add_argument("--allow-port", action="append", default=[], metavar="N",
                    help="allow CONNECT to this port only; repeatable")
    a = ap.parse_args()
    ALLOW_PORTS.update(int(p) for p in a.allow_port)
    if not a.listen:
        sys.stderr.write("socks2http: --listen is required (or BRIDGE_LISTEN); "
                         "no bind address is chosen for you\n")
        return 2
    listen_host, listen_port = parse_listen(a.listen)
    # default=None is required: with action="append" argparse would extend the default list, and a
    # second egress given on the command line would land on top of one silently taken from env.
    socks_values = a.socks or [v for v in [os.environ.get("SOCKS_UPSTREAM", "")] if v]
    ups = parse_upstreams(socks_values)
    if not ups:
        sys.stderr.write("socks2http: no --socks given and SOCKS_UPSTREAM is empty — "
                         "there is nothing to dial\n")
        return 2
    pool = Pool(ups, a.strategy, a.max_fails, a.fail_timeout)
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((listen_host, listen_port))
    srv.listen(128)
    status_payload = {"listen": f"{listen_host}:{listen_port}", "started": round(time.time(), 1),
                      "idle_timeout": a.idle_timeout, "max_conns": a.max_conns,
                      "allow_ports": sorted(ALLOW_PORTS) or "all"}
    # A thread per connection with no ceiling is an fd exhaustion you cannot answer with anything.
    slots = threading.Semaphore(a.max_conns)
    counters = Counters()
    sys.stderr.write(f"socks2http: http-connect on {listen_host}:{listen_port} -> "
                     f"socks5 [{', '.join(u.addr for u in ups)}] strategy={a.strategy} "
                     f"(idle={a.idle_timeout:g}s max={a.max_conns} "
                     f"ports={'all' if not ALLOW_PORTS else sorted(ALLOW_PORTS)})\n")
    if a.probe:
        ph, pp = split_hostport(a.probe, 443)
        threading.Thread(target=probe_loop, args=(pool, ph, pp, a.probe_interval),
                         daemon=True).start()
        sys.stderr.write(f"socks2http: probe {ph}:{pp} every {a.probe_interval:g} s\n")
    while True:
        conn, _ = srv.accept()
        if not slots.acquire(blocking=False):
            try:
                conn.sendall(b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 5\r\n"
                             b"Content-Length: 0\r\n\r\n")
            except OSError:
                pass
            conn.close()
            continue

        def worker(conn=conn):
            try:
                handle(conn, pool, a.idle_timeout, status_payload, counters)
            finally:
                slots.release()

        threading.Thread(target=worker, daemon=True).start()


if __name__ == "__main__":
    sys.exit(main())
