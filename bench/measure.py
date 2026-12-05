#!/usr/bin/env python3
"""Throughput and fairness instrument for a CONNECT bridge: produces the M5 go/no-go numbers.

Runs a system under test (SUT) inside a closed loopback environment -- a dummy SOCKS5 egress
and an origin server written here, so no network and no real egress is touched -- then ramps
concurrent long-lived tunnels and reports aggregate throughput, per-tunnel distribution, and
time-to-``200``. The same command measures the baseline bridge, the Rust daemon, or any other
binary that speaks HTTP CONNECT to a SOCKS5 upstream:

    # the 1x baseline
    measure.py --sut-cmd "{python} {bench}/refbridge.py --listen {proxy} --socks {socks_list}"

    # two egresses, so failover and stickiness are exercised
    measure.py --egresses 2 --sut-cmd "{python} {bench}/refbridge.py --listen {proxy} --socks {socks_list}"

    # another implementation, given its own command line
    measure.py --sut-cmd "gost -L http://{proxy} -F socks5://{socks_a}"

    # something already running
    measure.py --proxy 127.0.0.1:8080

Ramp shape follows docs/design/initial-design.md §12.4: 1, 2, 4, 8, 16 simultaneous tunnels,
each a single CONNECT held open while it downloads for ``--seconds``. The verdict rule is applied
to the *emitted* numbers, not to this file, and the absolute numbers of a live link stay outside
the repository (AGENTS.md §1).

What is measured, and why these numbers and not others:

  * aggregate throughput per level -- the go/no-go metric;
  * per-tunnel p50/p95 -- catches one tunnel starving the rest, which the aggregate hides;
  * time-to-``200`` -- the facade check (design §7): failover must not be visible as latency;
  * ``direct_connections`` -- the I1 negative test: every origin connection must have arrived
    through an egress. Any mismatch is a bridge that went direct, and the run fails.

Standard library only. Ports are OS-assigned unless ``--port-base`` declares a range, in which
case the whole range is checked free first (AGENTS.md §7).
"""
from __future__ import annotations

import argparse
import contextlib
import json
import re
import select
import shlex
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

CHUNK = 65536
MAX_RESPONSE_HEAD = 65536
LISTEN_BACKLOG = 128
EGRESS_BACKLOG = 256
DEFAULT_LOAD_SECONDS = 15.0
PUMP_DIRECTIONS = 2
PUMP_POLL_SEC = 5.0  # how long an idle relay waits before re-checking; data and EOF wake it earlier
# How a tunnel's body ended; only a short EOF is a defect, and _drain is what tells them apart.
ENDED_EOF = "eof"
ENDED_CAP = "cap"
ENDED_WINDOW = "window"
ENDED_ERROR = "error"
PORT_BYTES = 2

# SOCKS5 (RFC 1928) values this file speaks, named so the relay reads as a protocol.
SOCKS_VERSION = 5
SOCKS_METHOD_NONE = 0
SOCKS_COMMAND_CONNECT = 1
REPLY_SUCCEEDED = 0x00
REPLY_COMMAND_UNSUPPORTED = 0x07
REPLY_ADDRESS_UNSUPPORTED = 0x08
ATYP_IPV4 = 0x01
ATYP_DOMAIN = 0x03
ATYP_IPV6 = 0x04
BOUND_IPV4 = b"\x7f\x00\x00\x01"
ADDRESS_BYTES_BY_ATYP = {ATYP_IPV4: 4, ATYP_IPV6: 16}

HANDSHAKE_TIMEOUT = 30.0
UPSTREAM_TIMEOUT = 10.0
PROBE_TIMEOUT = 0.5
SUT_START_TIMEOUT = 20.0
SUT_STOP_TIMEOUT = 10.0
MAX_EGRESSSES = 4
MIB = 1024 * 1024
DEFAULT_TARGET_PORT = 443
TLS_TARGET_PORTS = (443, 8443)


SS_MIN_FIELDS = 4
LOOPBACK_PREFIXES = ("127.", "[::1]", "::1")
UNSET_ENDPOINT = ("127.0.0.1", 0)


class Target:
    """A real destination reached through a real egress, instead of the closed origin.

    Used by the live-path mode: the tunnel is the thing under test, so the far end must be a
    real server rather than the loopback origin. TLS is verified by default -- the harness must
    not become the man in the middle it promises not to be (design I3).
    """

    def __init__(self, text: str, path: str, max_bytes: int, *, tls: bool | None = None) -> None:
        host, _, port = text.rpartition(":")
        if not host:
            host, port = text, str(DEFAULT_TARGET_PORT)
        if not port.isdigit():
            raise SystemExit(f"error: --target {text!r} is not host[:port]")
        self.host, self.port = host, int(port)
        self.path = path if path.startswith("/") else f"/{path}"
        self.max_bytes = max_bytes
        self.tls = self.port in TLS_TARGET_PORTS if tls is None else tls

    @property
    def authority(self) -> str:
        """The ``host:port`` the CONNECT asks for."""
        return f"{self.host}:{self.port}"


class DirectWatch:
    """Samples the kernel's socket table to prove the SUT reached the target *through* the egress.

    In closed mode this is unnecessary -- the in-process origin counters already show that every
    connection arrived via an egress. Over a live path the only honest check is host-level: while
    the ramp runs, no socket owned by the SUT may be established to a peer that is neither loopback
    nor one of the declared egress peers (§12.2 item 9).
    """

    def __init__(self, pid: int | None, allowed_peers: set[str], interval: float = 0.2,
                 ss_path: str = "/usr/bin/ss") -> None:
        self.pid = pid
        self.allowed = {peer for peer in allowed_peers if peer}
        self.interval = interval
        self.ss_path = ss_path
        self.samples = 0
        self.offenders: dict[str, int] = {}
        self.unavailable: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Begin sampling; a missing ``ss`` is reported, never silently skipped."""
        if not Path(self.ss_path).exists():
            self.unavailable = f"{self.ss_path} not found: no host-level direct check"
            return
        self._thread = threading.Thread(target=self._loop, daemon=True, name="direct-watch")
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._sample_once()
            self._stop.wait(self.interval)

    def _sample_once(self) -> None:
        try:
            out = subprocess.run([self.ss_path, "-Htnp", "state", "established"],
                                 capture_output=True, text=True, timeout=5, check=False).stdout
        except (OSError, subprocess.TimeoutExpired):
            self.unavailable = "ss query failed: no host-level direct check"
            return
        self.samples += 1
        for peer in self._peers(out):
            if peer in self.offenders:
                self.offenders[peer] += 1
            else:
                self.offenders[peer] = 1

    def _peers(self, table: str) -> list[str]:
        peers = []
        for line in table.splitlines():
            fields = line.split()
            if len(fields) < SS_MIN_FIELDS:
                continue
            peer, owner = fields[3], " ".join(fields[4:])
            if peer.startswith(LOOPBACK_PREFIXES) or self._acceptable(peer):
                continue
            if self.pid is not None and f"pid={self.pid}" not in owner:
                continue
            peers.append(f"{peer} ({owner[:60]})")
        return peers

    def _acceptable(self, peer: str) -> bool:
        """A peer is legitimate when its host was declared as an egress endpoint."""
        host, _, _ = peer.rpartition(":")
        host = host.strip("[]")
        return any(host == allowed.strip("[]").rpartition(":")[0] for allowed in self.allowed)

    def stop(self) -> dict:
        """Stop sampling and return what was seen."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        return {
            "host_level_check": self.unavailable is None,
            "note": self.unavailable,
            "samples": self.samples,
            "direct_peers": sorted(self.offenders),
            "direct_connections": len(self.offenders),
        }


class SocksReplyError(Exception):
    """A SOCKS5 reply code to send back instead of a tunnel."""

    def __init__(self, rep: int) -> None:
        super().__init__(f"socks reply {rep:#x}")
        self.rep = rep


@dataclass(frozen=True)
class Endpoint:
    """A loopback address the bench either dials or hands to the SUT."""

    host: str
    port: int

    @property
    def addr(self) -> str:
        """The ``host:port`` spelling."""
        return f"{self.host}:{self.port}"

    @classmethod
    def parse(cls, text: str, fallback_host: str = "127.0.0.1") -> Endpoint:
        """Read ``host:port``; a missing host is the fallback, never a wildcard."""
        host, sep, port = text.rpartition(":")
        if not sep or not port.isdigit():
            raise SystemExit(f"error: {text!r} is not host:port")
        return cls(host or fallback_host, int(port))

    def connect(self, timeout: float = 15.0) -> socket.socket:
        """Open a client socket to this endpoint."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((self.host, self.port))
        return sock


def free_port() -> int:
    """An OS-assigned port, released immediately -- the default avoids every collision."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def assert_range_free(base: int, count: int) -> None:
    """Refuse to start on a range something else already holds (AGENTS.md §7)."""
    busy = []
    for port in range(base, base + count):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.settimeout(PROBE_TIMEOUT)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                busy.append(port)
    if busy:
        raise SystemExit(f"error: declared test ports in use: {busy} (refusing to collide)")


def quantile(values: list[float], fraction: float) -> float | None:
    """A nearest-rank quantile; ``None`` for no samples rather than a fabricated zero."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(fraction * (len(ordered) - 1)))]


def close_quietly(sock: socket.socket | None) -> None:
    """Half-close then close, ignoring the errors that a peer reset makes normal."""
    if sock is None:
        return
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    sock.close()


class Counters:
    """Thread-safe (connections, bytes) pair, counted when a stream finishes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conns = 0
        self._bytes = 0

    def accept(self, moved: int) -> None:
        """Record one finished stream."""
        with self._lock:
            self._conns += 1
            self._bytes += moved

    def snapshot(self) -> tuple[int, int]:
        """Current ``(connections, bytes)``."""
        with self._lock:
            return self._conns, self._bytes


@dataclass(frozen=True)
class OriginConfig:
    """How the far end answers: a body of a fixed size, dribbled at a chosen pace."""

    total_bytes: int
    chunk: int = CHUNK
    throttle_us: float = 0.0


def read_until_headers_end(sock: socket.socket) -> bytes | None:
    """Read to the blank line, or ``None`` if the peer hung up first."""
    request = b""
    while b"\r\n\r\n" not in request:
        piece = sock.recv(4096)
        if not piece:
            return None
        request += piece
    return request


def serve_origin(sock: socket.socket, stop: threading.Event, counters: Counters,
                 cfg: OriginConfig) -> None:
    """One connection, one streamed body, no keep-alive: a tunnel-shaped load, not a request mix.

    ``throttle_us`` paces the sender so a tunnel receives many small chunks instead of a few large
    ones. Without it a loopback path cannot reach the regime that made the reference implementation
    degrade: its cost is per syscall round-trip under the GIL, and a fast local path hides that
    behind a handful of huge reads.
    """
    moved = 0
    left = cfg.total_bytes
    try:
        sock.settimeout(1.0)
        if read_until_headers_end(sock) is None:
            return
        head = (b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: "
                + str(cfg.total_bytes).encode() + b"\r\nConnection: close\r\n\r\n")
        # The read timeout is for the request line only. Leaving it on the write side would turn a
        # relay that is legitimately slow -- backpressure from a loaded SUT -- into a timeout, a
        # silent truncation and a body that arrived short.
        sock.settimeout(None)
        sock.sendall(head)
        moved = len(head)
        payload = b"\0" * cfg.chunk
        while left > 0 and not stop.is_set():
            piece = payload[: min(left, cfg.chunk)]
            sock.sendall(piece)
            moved += len(piece)
            left -= len(piece)
            if cfg.throttle_us:
                time.sleep(cfg.throttle_us / 1_000_000)
        if left:
            print(f"WARN: origin stopped {left} bytes short of the body it announced", file=sys.stderr)
    except OSError as exc:
        # Our own write failure, reported rather than swallowed: it is the one way this harness can
        # produce a short body, and a silent short body looks exactly like a fast level.
        print(f"WARN: origin wrote {moved} of {cfg.total_bytes} bytes then {type(exc).__name__}",
              file=sys.stderr)
    finally:
        counters.accept(moved)
        close_quietly(sock)


class Listener:
    """An accept-loop thread over a loopback listener, with the per-connection worker injected."""

    def __init__(self, name: str, backlog: int, worker: Callable[[socket.socket], None]) -> None:
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(backlog)
        self.address = Endpoint("127.0.0.1", self.socket.getsockname()[1])
        self.stop = threading.Event()
        self._worker = worker
        threading.Thread(target=self._loop, name=name, daemon=True).start()

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self.socket.accept()
            except OSError:
                return
            threading.Thread(target=self._worker, args=(conn,), daemon=True).start()

    def close(self) -> None:
        """Stop accepting; in-flight streams keep their own timeouts."""
        self.stop.set()
        self.socket.close()


def recv_exact(conn: socket.socket, count: int) -> bytes:
    """Read exactly ``count`` bytes or fail -- a SOCKS5 field is never partial."""
    buf = b""
    while len(buf) < count:
        piece = conn.recv(count - len(buf))
        if not piece:
            raise OSError("egress: closed mid-handshake")
        buf += piece
    return buf


def read_connect_target(conn: socket.socket) -> int:
    """Consume a SOCKS5 request past its 4-byte header and return the requested port."""
    head = recv_exact(conn, 4)
    if head[1] != SOCKS_COMMAND_CONNECT:
        raise SocksReplyError(REPLY_COMMAND_UNSUPPORTED)
    atyp = head[3]
    if atyp in ADDRESS_BYTES_BY_ATYP:
        recv_exact(conn, ADDRESS_BYTES_BY_ATYP[atyp])
    elif atyp == ATYP_DOMAIN:
        (length,) = recv_exact(conn, 1)
        recv_exact(conn, length)
    else:
        raise SocksReplyError(REPLY_ADDRESS_UNSUPPORTED)
    return int.from_bytes(recv_exact(conn, PORT_BYTES), "big")


def pump(a: socket.socket, b: socket.socket) -> int:
    """Relay both ways with real backpressure; the count is what reached the client.

    The sockets stay blocking on purpose. A non-blocking ``sendall`` raises ``BlockingIOError`` the
    moment a peer's receive buffer fills, and the ``OSError`` guard below would then end the relay in
    the middle of a body: the client saw EOF and the level reported a *fast* number for work that was
    never transferred. Blocking sends turn that into backpressure, which is what a relay owes both
    ends.
    """
    moved = 0
    pairs = [a, b]
    try:
        while len(pairs) == PUMP_DIRECTIONS:
            readable, _, exceptional = select.select(pairs, [], pairs, PUMP_POLL_SEC)
            if exceptional:
                break
            if not readable:
                continue          # idle either way; data and EOF both wake select at once
            for src in readable:
                data = src.recv(CHUNK)
                if not data:
                    pairs.remove(src)
                    continue
                if src is b:
                    moved += len(data)
                (b if src is a else a).sendall(data)
    except OSError as exc:
        # The relay's own failure is reported, never absorbed: an early return here truncates a body,
        # and a truncated body has already been mistaken for a fast level once in this harness.
        print(f"WARN: relay ended after {moved} bytes toward the client: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return moved
    return moved


def relay_connection(conn: socket.socket, origin: Endpoint, counters: Counters,
                     delay_ms: float = 0.0) -> None:
    """Minimal SOCKS5 server: greeting, CONNECT, the 4-byte reply, then pump.

    Any name it is asked for maps to the local origin, so the bench never reaches outside loopback
    and the ``ATYP=3`` path is the one actually exercised (design I2).
    """
    moved = 0
    upstream = None
    try:
        conn.settimeout(HANDSHAKE_TIMEOUT)
        head = recv_exact(conn, 2)
        methods = recv_exact(conn, head[1])
        if head[0] != SOCKS_VERSION or SOCKS_METHOD_NONE not in methods:
            return
        conn.sendall(bytes([SOCKS_VERSION, SOCKS_METHOD_NONE]))
        port = read_connect_target(conn)
        if delay_ms:
            time.sleep(delay_ms / 1000)
        upstream = socket.create_connection((origin.host, port or origin.port),
                                            timeout=UPSTREAM_TIMEOUT)
        conn.sendall(bytes([SOCKS_VERSION, REPLY_SUCCEEDED, 0x00, ATYP_IPV4]) + BOUND_IPV4
                     + port.to_bytes(PORT_BYTES, "big"))
        moved = pump(conn, upstream)
    except SocksReplyError as refused:
        conn.sendall(bytes([SOCKS_VERSION, refused.rep, 0x00, ATYP_IPV4]) + BOUND_IPV4
                     + b"\x00" * PORT_BYTES)
    except OSError:
        pass
    finally:
        counters.accept(moved)
        for sock in (upstream, conn):
            close_quietly(sock)


@dataclass
class Egress:
    """One dummy egress: its listener, the traffic it carried, and whether it is dead."""

    listener: Listener
    counters: Counters = field(default_factory=Counters)
    dead: bool = False

    @property
    def addr(self) -> str:
        """The SOCKS5 endpoint handed to the SUT."""
        return self.listener.address.addr


def build_egress(origin: Endpoint, delay_ms: float, *, dead: bool) -> Egress:
    """Start one dummy egress relaying toward ``origin``.

    A dead egress hangs up and counts nothing, so it can never be mistaken for traffic that
    reached the origin -- that is what makes the no-direct-connection check meaningful.
    """
    counters = Counters()

    def handle(conn: socket.socket) -> None:
        if dead:
            conn.close()
            return
        relay_connection(conn, origin, counters, delay_ms)

    return Egress(listener=Listener("egress", EGRESS_BACKLOG, handle), counters=counters,
                  dead=dead)


@dataclass
class Environment:
    """The world a SUT is measured inside: the closed loopback trio, or a live target."""

    origin: Listener | None
    egresses: list[Egress]
    counters: Counters
    target: Target | None = None
    external_egresses: tuple[str, ...] = ()
    tunnel_bytes: int = 0  # what one tunnel must move for its level to count (design §21.1)

    @property
    def closed(self) -> bool:
        """True when the origin and the egresses are the harness's own loopback objects."""
        return self.target is None

    @property
    def egress_endpoints(self) -> list[str]:
        """What ``{socks_list}`` expands to: dummy endpoints, or the operator's real ones."""
        if self.external_egresses:
            return list(self.external_egresses)
        return [egress.addr for egress in self.egresses]

    @property
    def dial_authority(self) -> tuple[str, int]:
        """What the load generator CONNECTs to in this run.

        In closed mode the name is a deliberate non-literal: it forces the egress to resolve it,
        which is the ``ATYP=3`` behaviour under test (I2).
        """
        if self.target is not None:
            return self.target.host, self.target.port
        return "origin.test", self.origin.address.port if self.origin else 0

    def close(self) -> None:
        """Stop the origin and every egress; a live-mode run built neither."""
        if self.origin is not None:
            self.origin.close()
        for egress in self.egresses:
            egress.listener.close()


def _ss_table(ss_path: str, args: list[str]) -> str:
    """One ``ss`` query as text; an empty string when the tool is missing or refused."""
    try:
        return subprocess.run([ss_path, *args], capture_output=True, text=True,
                              timeout=5, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def discover_listener_pid(port: int, ss_path: str = "/usr/bin/ss") -> int | None:
    """The pid owning a listening TCP port, so an already-running SUT can be watched too."""
    for line in _ss_table(ss_path, ["-Hltnp", f"sport = :{port}"]).splitlines():
        found = re.search(r"pid=(\d+)", line)
        if found:
            return int(found.group(1))
    return None


def discover_egress_peers(port: int, ss_path: str = "/usr/bin/ss") -> set[str]:
    """Peers of the process holding a SOCKS endpoint -- the tunnel's far end, legitimately remote.

    Reading them from the kernel beats asking the operator to type an address: the whitelist then
    matches what is actually carrying the traffic at run time.
    """
    pid = discover_listener_pid(port, ss_path)
    if pid is None:
        return set()
    peers = set()
    for line in _ss_table(ss_path, ["-Htnp", "state", "established"]).splitlines():
        if f"pid={pid}" not in line:
            continue
        fields = line.split()
        if len(fields) >= SS_MIN_FIELDS:
            peers.add(fields[3])
    return peers


# ----------------------------------------------------------------------------------------------
# system under test


class Sut:
    """Either spawn a SUT from a command line, or drive one that is already listening."""

    def __init__(self, args: argparse.Namespace, proxy_port: int, env: Environment) -> None:
        self.args = args
        self.env = env
        self.address = Endpoint.parse(args.proxy) if args.proxy else Endpoint("127.0.0.1", proxy_port)
        self.process: subprocess.Popen | None = None

    def substitutions(self) -> dict[str, str]:
        """The template values a ``--sut-cmd`` may reference."""
        endpoints = self.env.egress_endpoints
        dial_host, dial_port = self.env.dial_authority
        return {
            "proxy": self.address.addr,
            "proxy_port": str(self.address.port),
            "socks_a": endpoints[0],
            "socks_b": endpoints[1] if len(endpoints) > 1 else endpoints[0],
            "socks_list": ",".join(endpoints),
            "origin": f"{dial_host}:{dial_port}",
            "origin_port": str(dial_port),
            "target": dial_host + ":" + str(dial_port),
            "python": sys.executable,
            "bench": str(Path(__file__).resolve().parent),
        }

    def start(self) -> int | None:
        """Launch the SUT when one must be launched; return its pid, or ``None`` for ``--proxy``."""
        if self.args.proxy:
            return None
        command = self.args.sut_cmd.format(**self.substitutions())
        with Path(self.args.stderr_log).open("ab") as handle:
            self.process = subprocess.Popen(shlex.split(command), stdout=handle, stderr=handle)
            self._wait_listening()
        return self.process.pid

    def _wait_listening(self) -> None:
        deadline = time.monotonic() + SUT_START_TIMEOUT
        while time.monotonic() < deadline:
            if self.process is not None and self.process.poll() is not None:
                raise SystemExit(f"error: SUT exited with {self.process.returncode}; "
                                 f"see {self.args.stderr_log}")
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(PROBE_TIMEOUT)
                if probe.connect_ex((self.address.host, self.address.port)) == 0:
                    return
            time.sleep(0.05)
        raise SystemExit(f"error: SUT did not listen on {self.address.addr}")

    def stop(self) -> None:
        """Terminate what this process started; an external ``--proxy`` is left alone."""
        if self.process is None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=SUT_STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=SUT_STOP_TIMEOUT)
        self.process = None


# ----------------------------------------------------------------------------------------------
# load


@dataclass
class TunnelOutcome:
    """What one tunnel did: the answer it got, how long the handshake took, what it moved.

    ``ended`` says *why* the body stopped, which is the difference between a measurement and a
    defect: a window that ran out is a rate, a stream the far end cut short is a failed transfer.
    """

    bytes: int = 0
    handshake_ms: float = 0.0
    status: str | None = None
    error: str | None = None
    ended: str = ENDED_ERROR


def open_tunnel(proxy: Endpoint, dial: Endpoint, seconds: float,
                stop: threading.Event, target: Target | None = None) -> TunnelOutcome:
    """CONNECT once, then hold the tunnel open while it downloads.

    In closed mode the tunnel leads to the harness's own cleartext origin. In live mode it leads to
    a real server, so the request is made over TLS with that server's name: verified, never
    intercepted (design I3).
    """
    began = time.monotonic()
    outcome = TunnelOutcome()
    try:
        sock = proxy.connect()
        try:
            authority = dial.addr
            sock.sendall(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode())
            head = read_until_headers_end(sock)
            if head is None or len(head) > MAX_RESPONSE_HEAD:
                raise ConnectionError("closed or oversized during CONNECT response")
            outcome.handshake_ms = (time.monotonic() - began) * 1000.0
            outcome.status = head.split(b" ", 2)[1].decode(errors="replace")
            if not outcome.status.startswith("200"):
                outcome.error = f"proxy answered {outcome.status}"
                return outcome
            stream = _upgrade(sock, dial.host, target)
            outcome.bytes, outcome.ended = _drain(stream, seconds, stop, target)
        finally:
            sock.close()
    except Exception as exc:  # noqa: BLE001 -- reported per tunnel, never raised over the run
        if not outcome.handshake_ms:
            outcome.handshake_ms = (time.monotonic() - began) * 1000.0
        outcome.error = outcome.error or f"{type(exc).__name__}: {exc}"
    return outcome


def _upgrade(sock: socket.socket, host: str, target: Target | None) -> socket.socket:
    """Wrap a fresh tunnel in TLS when the destination is a real HTTPS server."""
    if target is None or not target.tls:
        request = f"GET /stream HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n"
        sock.sendall(request.encode())
        return sock
    context = ssl.create_default_context()
    secure = context.wrap_socket(sock, server_hostname=host)
    request = (f"GET {target.path} HTTP/1.1\r\nHost: {host}\r\nUser-Agent: morok-bench\r\n"
               f"Accept-Encoding: identity\r\nConnection: close\r\n\r\n")
    secure.sendall(request.encode())
    return secure


def _drain(stream: socket.socket, seconds: float, stop: threading.Event,
           target: Target | None) -> tuple[int, str]:
    """Read one tunnel to its end, and report *how* it ended.

    ``cap`` means the transfer got everything it asked for, ``window`` means the measurement window
    ran out with the stream still healthy, ``eof`` means the far end hung up while the window still
    had time. Only the last is a defect, and telling them apart is what makes a low byte count
    interpretable instead of merely small (design §21.1).
    """
    deadline = time.monotonic() + seconds
    received = 0
    cap = target.max_bytes if target is not None else 0
    ended = ENDED_WINDOW
    while time.monotonic() < deadline and not stop.is_set():
        data = stream.recv(CHUNK)
        if not data:
            ended = ENDED_EOF
            break
        received += len(data)
        if cap and received >= cap:
            ended = ENDED_CAP
            break
    return received, ended


def run_level(sut: Sut, env: Environment, tunnels: int, seconds: float) -> dict:
    """Run one concurrency level and reduce it to a report row."""
    stop = threading.Event()
    results: list[TunnelOutcome] = []
    lock = threading.Lock()

    def worker() -> None:
        dial = Endpoint(*env.dial_authority)
        outcome = open_tunnel(sut.address, dial, seconds, stop, env.target)
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(tunnels)]
    began = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    wall = max(time.monotonic() - began, 1e-9)

    total = sum(item.bytes for item in results)
    per_tunnel = [item.bytes / wall / MIB for item in results if item.bytes]
    handshakes = [item.handshake_ms for item in results]
    errors: dict[str, int] = {}
    for item in results:
        if item.error:
            errors[item.error] = errors.get(item.error, 0) + 1
    # A tunnel that got its `200` and moved less than the body is not a fast level. Two endings look
    # alike in the byte count and mean opposite things: the window running out is a rate, the far end
    # hanging up inside the window is a failed transfer (design §21.1).
    truncated = sum(1 for item in results if not item.error and item.ended == ENDED_EOF
                    and item.bytes < env.tunnel_bytes)
    windowed = sum(1 for item in results if not item.error and item.ended == ENDED_WINDOW)
    requested = tunnels * env.tunnel_bytes
    return {
        "tunnels": tunnels,
        "wall_sec": round(wall, 3),
        "bytes": total,
        "expected_bytes": requested,
        "delivered": round(total / requested, 4) if requested else None,
        "incomplete_tunnels": truncated,
        "window_limited_tunnels": windowed,
        "aggregate_mib_s": round(total / wall / MIB, 3),
        "per_tunnel_p50_mib_s": round(quantile(per_tunnel, 0.50) or 0.0, 3),
        "per_tunnel_p95_mib_s": round(quantile(per_tunnel, 0.95) or 0.0, 3),
        "time_to_200_p50_ms": round(quantile(handshakes, 0.50) or 0.0, 2),
        "time_to_200_p95_ms": round(quantile(handshakes, 0.95) or 0.0, 2),
        "errors": errors,
    }


# ----------------------------------------------------------------------------------------------
# runner


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Read and validate the command line; every default here is the safe one."""
    ap = argparse.ArgumentParser(
        description="measure a CONNECT bridge: aggregate, distribution, facade")
    ap.add_argument("--sut-cmd", help="command line to start the SUT; {proxy} {socks_a} {socks_b} "
                                      "{socks_list} {origin} {python} {bench} are substituted")
    ap.add_argument("--proxy", help="host:port of an already-running SUT (skips --sut-cmd)")
    ap.add_argument("--egresses", type=int, default=1,
                    help=f"dummy SOCKS5 egresses to expose (1-{MAX_EGRESSSES})")
    ap.add_argument("--egress-delay-ms", type=float, default=0.0,
                    help="per-tunnel connect delay, to hold latency comparable between runs")
    ap.add_argument("--egress-dead", default="",
                    help="1-based indexes of egresses that refuse every connection; with two "
                         "egresses and --strategy fifo this forces one failover per request")
    ap.add_argument("--tunnels", default="1,2,4,8,16", help="comma-separated concurrency levels")
    ap.add_argument("--seconds", type=float, default=DEFAULT_LOAD_SECONDS,
                    help="how long each tunnel is held open")
    ap.add_argument("--origin-bytes", type=int, default=32 * MIB,
                    help="body size per tunnel; large enough that setup noise does not dominate")
    ap.add_argument("--origin-chunk", type=int, default=CHUNK,
                    help="bytes per origin write; smaller means more syscalls per tunnel")
    ap.add_argument("--origin-throttle-us", type=float, default=0.0,
                    help="pause between origin writes; reproduces the slow-link regime where the "
                         "reference implementation loses to itself")
    ap.add_argument("--port-base", type=int, default=0,
                    help="declared test port range start; 0 means OS-assigned ports")
    ap.add_argument("--out", default="", help="write the JSON report here")
    ap.add_argument("--label", default="sut", help="name for this SUT in the report")
    ap.add_argument("--stderr-log", default="/dev/null", help="where the SUT's stderr goes")
    ap.add_argument("--target", help="live-path mode: a real host[:port] behind a real egress "
                                     "instead of the harness's own origin")
    ap.add_argument("--target-path", default="/", help="what to request over a live tunnel")
    ap.add_argument("--target-bytes", type=int, default=32 * MIB,
                    help="stop a live tunnel after this many bytes; caps what leaves the machine")
    ap.add_argument("--egress-socks", action="append", default=[], metavar="HOST:PORT",
                    help="a real SOCKS endpoint the SUT is configured with; its owning process' "
                         "peers become the whitelist for the direct-connection check")
    ap.add_argument("--watch-pid", type=int, default=0,
                    help="restrict the direct-connection check to one pid (default: discover it)")
    ap.add_argument("--no-watch", action="store_true",
                    help="skip the host-level check (closed mode never needs it)")
    ap.add_argument("--allow-partial", action="store_true",
                    help="report levels whose streams were cut short inside the window; by default "
                         "such a level fails the run, because a truncated body looks like a fast one")
    args = ap.parse_args(argv)

    if bool(args.sut_cmd) == bool(args.proxy):
        raise SystemExit("error: exactly one of --sut-cmd or --proxy is required")
    if not 1 <= args.egresses <= MAX_EGRESSSES:
        raise SystemExit(f"error: --egresses must be between 1 and {MAX_EGRESSSES}")
    if not args.tunnels.strip(", "):
        raise SystemExit("error: --tunnels needs at least one concurrency level")
    dead = {int(value) for value in args.egress_dead.split(",") if value.strip()}
    if dead - set(range(1, args.egresses + 1)):
        raise SystemExit(f"error: --egress-dead {sorted(dead)} names egresses that do not exist")
    return args


def build_environment(args: argparse.Namespace, stop: threading.Event) -> Environment:
    """Closed mode: the harness's own origin and dummy egresses. Live mode: a real target only."""
    counters = Counters()
    if args.target:
        target = Target(args.target, args.target_path, args.target_bytes)
        external = tuple(piece.strip() for value in args.egress_socks
                         for piece in value.split(",") if piece.strip())
        if not external and not args.proxy:
            raise SystemExit("error: live-target mode needs --proxy (an existing bridge) or "
                             "--egress-socks (a real SOCKS endpoint for the SUT to use)")
        return Environment(origin=None, egresses=[], counters=counters, target=target,
                           external_egresses=external, tunnel_bytes=args.target_bytes)

    cfg = OriginConfig(total_bytes=args.origin_bytes, chunk=args.origin_chunk,
                       throttle_us=args.origin_throttle_us)
    origin = Listener("origin", LISTEN_BACKLOG,
                      lambda conn: serve_origin(conn, stop, counters, cfg))
    dead = {int(value) for value in args.egress_dead.split(",") if value.strip()}
    egresses = [build_egress(origin.address, args.egress_delay_ms, dead=index in dead)
                for index in range(1, args.egresses + 1)]
    return Environment(origin=origin, egresses=egresses, counters=counters,
                       tunnel_bytes=args.origin_bytes)


def run_ramp(args: argparse.Namespace, sut: Sut, env: Environment, report: dict) -> None:
    """Drive every concurrency level, printing one line as each finishes."""
    for level in [int(value) for value in args.tunnels.split(",") if value.strip()]:
        outcome = run_level(sut, env, level, args.seconds)
        report["levels"].append(outcome)
        delivered = outcome["delivered"]
        body = f"delivered {delivered * 100:5.1f}%" if delivered is not None else "delivered   n/a"
        if outcome["incomplete_tunnels"]:
            body += f" SHORT({outcome['incomplete_tunnels']})"
        if outcome["window_limited_tunnels"]:
            body += f" win({outcome['window_limited_tunnels']})"
        print(f"{level:>4} tunnels  {outcome['aggregate_mib_s']:>9} MiB/s   "
              f"tunnel p50 {outcome['per_tunnel_p50_mib_s']:>7} "
              f"p95 {outcome['per_tunnel_p95_mib_s']:>7}   "
              f"200 p50 {outcome['time_to_200_p50_ms']:>7} "
              f"p95 {outcome['time_to_200_p95_ms']:>7}   "
              f"errors {sum(outcome['errors'].values())}   {body}", flush=True)


def check_invariant(env: Environment, report: dict, watch: DirectWatch | None) -> None:
    """Closed mode counts streams in-process; live mode reads the kernel's socket table."""
    if env.closed:
        origin_conns, _origin_bytes = env.counters.snapshot()
        relayed = sum(egress.counters.snapshot()[0] for egress in env.egresses)
        report["origin_connections"] = origin_conns
        report["egress_connections"] = relayed
        report["direct_connections"] = origin_conns - relayed
        report["invariant_ok"] = report["direct_connections"] == 0
        report["check"] = "closed-counters"
    else:
        seen = watch.stop() if watch is not None else {
            "host_level_check": False, "samples": 0, "direct_peers": [], "direct_connections": 0,
            "note": "skipped (--no-watch) or it could not be set up; see the WARN above"}
        report["check"] = "host-sockets" if seen["host_level_check"] else "unavailable"
        report["host_samples"] = seen["samples"]
        report["direct_peers"] = seen["direct_peers"]
        report["direct_connections"] = seen["direct_connections"]
        report["invariant_ok"] = bool(seen["host_level_check"]) and seen["direct_connections"] == 0
        if not seen["host_level_check"]:
            report["invariant_note"] = seen["note"]
        elif not any(level["bytes"] for level in report["levels"]):
            # Zero successful bytes means the check watched an idle process: it proves nothing, in
            # either direction, and must not be read as a pass.
            report["check"] = "unavailable"
            report["invariant_ok"] = False
            report["invariant_note"] = "no tunnel carried traffic, so there was nothing to observe"
    if report["invariant_ok"]:
        return
    if report["check"] == "unavailable":
        print(f"NOT RUN: the direct-connection check did not run -- "
              f"{report.get('invariant_note', 'no reason given')}", file=sys.stderr)
        return
    print(f"FAIL: {report['direct_connections']} connection(s) reached a destination without "
          f"traversing an egress -- the bridge went direct (design I1)", file=sys.stderr)


def check_completion(env: Environment, report: dict, args: argparse.Namespace) -> bool:
    """Refuse to publish a rate for a level whose streams were cut short.

    A tunnel can stop below the announced body for two reasons, and only one of them is a defect: the
    measurement window running out with the stream healthy (a rate, and the expected shape of a busy
    level), or the far end hanging up inside the window (a transfer that never happened, reported as
    a fast level). This fails the run on the second and only reports the first (design §21.1).
    """
    short = [level["tunnels"] for level in report["levels"] if level["incomplete_tunnels"]]
    windowed = [level["tunnels"] for level in report["levels"] if level["window_limited_tunnels"]]
    report["levels_incomplete"] = short
    report["levels_window_limited"] = windowed
    if windowed:
        print(f"note: level(s) {', '.join(map(str, windowed))} ran the window out with bodies still "
              f"open; their aggregate is a steady-state rate, not a completion", file=sys.stderr)
    if not short:
        return True
    if args.allow_partial:
        print(f"WARN: level(s) {', '.join(map(str, short))} had bodies cut short mid-window; accepted "
              f"by --allow-partial, so their rates are not comparable with completed levels",
              file=sys.stderr)
        return True
    print(f"FAIL: level(s) {', '.join(map(str, short))} closed streams before "
          f"{env.tunnel_bytes} bytes per tunnel with the window still open -- a truncated body is not "
          f"a fast level. Fix the cut, or pass --allow-partial to report it anyway", file=sys.stderr)
    return False


def build_watch(args: argparse.Namespace, env: Environment, launched_pid: int | None
                ) -> DirectWatch | None:
    """In live mode, decide what to watch: the SUT pid and the peers an egress may talk to.

    The pid is the process whose sockets must stay inside the tunnel: the one we launched, the one
    the owner named, or the one listening on the measured proxy port. The egress endpoint is only
    used to discover the tunnel's far end, which is the one legitimate remote peer.
    """
    if env.closed or args.no_watch:
        return None
    pid = args.watch_pid or launched_pid
    if pid is None and args.proxy:
        _, _, port = args.proxy.rpartition(":")
        if port.isdigit():
            pid = discover_listener_pid(int(port))
    allowed: set[str] = set()
    for endpoint in env.egress_endpoints:
        _, _, port = endpoint.rpartition(":")
        if port.isdigit():
            allowed |= discover_egress_peers(int(port))
    if pid is None:
        print("WARN: cannot identify the SUT process, so no socket can be attributed to it -- the "
              "direct-connection check reports 'not run'; name the process with --watch-pid",
              file=sys.stderr)
        return None
    if not allowed:
        # Without a discovered egress peer the whitelist has nothing legitimate in it, and every
        # remote socket of the SUT would read as a leak -- a false failure on a tunnel that is merely
        # down. The check declines rather than guessing.
        print("WARN: no egress peers discovered behind --egress-socks, so the direct-connection check "
              "has nothing to allow -- is the tunnel up? Reporting the check as not run",
              file=sys.stderr)
        return None
    return DirectWatch(pid=pid, allowed_peers=allowed)


def write_report(report: dict, destination: str) -> None:
    """Emit the JSON record, to a file when asked and to stderr otherwise."""
    payload = json.dumps(report, indent=2) + "\n"
    if destination:
        Path(destination).write_text(payload, encoding="utf-8")
        print(f"report: {destination}", file=sys.stderr)
    else:
        print(payload, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """Build the environment, ramp through it, check the invariant, publish the report."""
    args = parse_args(argv)
    stop = threading.Event()
    if args.port_base:
        assert_range_free(args.port_base, 1 + args.egresses + 1)
    env = build_environment(args, stop)
    sut = Sut(args, args.port_base or free_port(), env)
    report: dict = {
        "label": args.label, "sut_cmd": args.sut_cmd, "proxy": sut.address.addr,
        "mode": "live-target" if env.target else "closed-loopback",
        "target": env.target.authority if env.target else None,
        "egresses": env.egress_endpoints,
        "egress_delay_ms": args.egress_delay_ms,
        "dead_egresses": sorted({int(v) for v in args.egress_dead.split(",") if v.strip()}),
        "seconds_per_level": args.seconds, "levels": [],
        "direct_connections": 0, "invariant_ok": None,
    }
    if env.closed:
        report.update({"origin_bytes": args.origin_bytes, "origin_chunk": args.origin_chunk,
                       "origin_throttle_us": args.origin_throttle_us})
    watch: DirectWatch | None = None
    try:
        launched = sut.start()
        watch = build_watch(args, env, launched)
        if watch is not None:
            watch.start()
        run_ramp(args, sut, env, report)
    finally:
        sut.stop()
        stop.set()
        env.close()
    check_invariant(env, report, watch)
    verdict = bool(report["invariant_ok"])
    verdict = check_completion(env, report, args) and verdict
    write_report(report, args.out)
    return 0 if verdict else 1


if __name__ == "__main__":
    sys.exit(main())
