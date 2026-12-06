#!/usr/bin/env python3
"""Self-test for `pyproto/socks2http.py`: CONNECT -> SOCKS5 -> target, with a raw client.

Covered: a single egress, IPv4 and domain targets, a `502` with a reason, several egresses
(failover without losing the first request), `hash` determinism, the active probe, and
`GET /_bridge/status`. Fully offline — own relay, own target, nothing on a deployment port.

Ports are assigned by the kernel and the bridge is waited for by connecting, not by sleeping:
AGENTS.md §4 forbids a sleep as a synchronisation device, and a fixed test-port block is how a
development build ends up colliding with a live listener (§27.3).

    python3 pyproto/test_bridge.py

Exit status is non-zero if any check failed; every failure is named in the summary line.
"""
from __future__ import annotations

import json
import os
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
# Same knob as MOROK_MEASURE_PATH in bench/test_measure.py: point the suite at another copy of the
# program to compare two builds of it against one set of assertions.
BRIDGE_PY = os.environ.get("MOROK_BRIDGE_PATH", os.path.join(HERE, "socks2http.py"))
CONNECT_TIMEOUT = 10.0
READY_TIMEOUT = 15.0


def free_port() -> int:
    """A port the kernel just gave us, released for the caller to bind.

    Only used for the bridge, which is a subprocess and so cannot report its own bound port;
    the in-process listeners bind port 0 and read the number back instead.
    """
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def read_exact(s: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise OSError("closed during handshake")
        buf += chunk
    return buf


class Target(BaseHTTPRequestHandler):
    def do_GET(self):
        body = f"target-ok path={self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def relay_cli(cli: socket.socket, seen: list[str]) -> None:
    try:
        # The greeting is VER(1) + NMETHODS(1) + METHODS(N). Reading "two bytes and answer"
        # leaves one byte in the stream and desynchronises the next message — which is how this
        # test once saw zero targets.
        read_exact(cli, 1)                             # VER
        (nmethods,) = read_exact(cli, 1)
        read_exact(cli, nmethods)                      # METHODS
        cli.sendall(b"\x05\x00")                       # choose "no authentication"
        atyp = read_exact(cli, 4)[3]
        if atyp == 1:
            host = socket.inet_ntoa(read_exact(cli, 4))
        elif atyp == 3:
            (ln,) = read_exact(cli, 1)
            host = read_exact(cli, ln).decode()
        else:
            host = socket.inet_ntop(socket.AF_INET6, read_exact(cli, 16))
        (port,) = struct.unpack(">H", read_exact(cli, 2))
        seen.append(f"{host}:{port}")
        up = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
        cli.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack(">H", port))
        socks = [cli, up]
        for s in socks:
            s.setblocking(False)  # noqa: FBT003 -- the stdlib spelling of non-blocking
        while True:
            r, _, _ = select.select(socks, [], [], 8)
            if not r:
                break
            for s in r:
                d = up if s is cli else cli
                data = s.recv(65536)
                if not data:
                    return
                d.sendall(data)
    except Exception:                                  # noqa: BLE001 -- a relay thread never fails the run
        pass
    finally:
        cli.close()


def socks_srv(srv: socket.socket, seen: list[str]) -> None:
    srv.listen(16)
    while True:
        c, _ = srv.accept()
        threading.Thread(target=relay_cli, args=(c, seen), daemon=True).start()


def start_socks_server(seen: list[str]) -> tuple[socket.socket, int]:
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    threading.Thread(target=socks_srv, args=(srv, seen), daemon=True).start()
    return srv, port


def start_bridge(port: int, socks: str, extra: tuple[str, ...] = ()) -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, BRIDGE_PY, "--listen", f"127.0.0.1:{port}",
                             "--socks", socks, *extra])
    wait_port(port)
    return proc


def wait_port(port: int, timeout: float = READY_TIMEOUT) -> None:
    """Block until something accepts on the port, or fail the run naming the port."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=1.0)
            s.close()
            return
        except OSError:
            time.sleep(0.05)
    sys.exit(f"nothing is listening on test port {port} after {timeout:g} s")


def read_head(s: socket.socket) -> tuple[bytes, bytes]:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf.split(b"\r\n", 1)[0], buf.partition(b"\r\n\r\n")[2]


def connect_and_request(port: int, target_port: int, host: str, path: str) -> tuple[str, str]:
    """A curl-like client: CONNECT to the bridge, then HTTP inside the tunnel."""
    s = socket.create_connection(("127.0.0.1", port), timeout=CONNECT_TIMEOUT)
    s.sendall(f"CONNECT {host}:{target_port} HTTP/1.1\r\nHost: {host}:{target_port}\r\n\r\n".encode())
    head, rest = read_head(s)
    status = head.split(b"\r\n", 1)[0].decode()
    if "200" not in status:
        s.close()
        return status, rest[:120].decode(errors="replace")
    s.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}:{target_port}\r\nConnection: close\r\n\r\n".encode())
    body = rest
    while True:
        chunk = s.recv(4096)
        if not chunk:
            break
        body += chunk
    s.close()
    return status, body.decode(errors="replace")


def raw_http(port: int, path: str) -> tuple[str, bytes]:
    s = socket.create_connection(("127.0.0.1", port), timeout=CONNECT_TIMEOUT)
    s.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode())
    data = b""
    while True:
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
    s.close()
    head, body = data.split(b"\r\n", 1)[0], data.partition(b"\r\n\r\n")[2]
    return head.decode(), body


def wait_status_dead(port: int, timeout: float) -> dict:
    """Poll the status document until the first egress is marked dead."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        _, body = raw_http(port, "/_bridge/status")
        try:
            up = json.loads(body)["upstreams"][0]
        except Exception:                              # noqa: BLE001 -- keep polling on a short read
            time.sleep(0.2)
            continue
        if not up["alive"]:
            return up
        time.sleep(0.2)
    sys.exit(f"the probe never marked the dead egress within {timeout:g} s")


fails: list[str] = []
seen_a: list[str] = []
seen_b: list[str] = []

tgt_sock = ThreadingHTTPServer(("127.0.0.1", 0), Target)
TARGET_PORT = tgt_sock.server_address[1]
threading.Thread(target=tgt_sock.serve_forever, daemon=True).start()
_, SOCKS_A = start_socks_server(seen_a)
_, SOCKS_B = start_socks_server(seen_b)
DEAD_SOCKS = free_port()               # nothing ever binds it: a refused CONNECT

BRIDGE = free_port()
DEAD_BRIDGE = free_port()
HASH_BRIDGE = free_port()
FO_BRIDGE = free_port()
PROBE_BRIDGE = free_port()

procs: list[subprocess.Popen] = []
print(f"suite: {BRIDGE_PY}")
try:
    print("=== one egress ===")
    br = start_bridge(BRIDGE, f"127.0.0.1:{SOCKS_A}")
    procs.append(br)
    for label, h in (("domain", "localhost"), ("ipv4", "127.0.0.1")):
        st, body = connect_and_request(BRIDGE, TARGET_PORT, h, f"/{label}")
        ok = "200" in st and "target-ok" in body
        last = body.strip().splitlines()[-1][:52] if body.strip() else ""
        print(f"  {label:6} {h:10} -> {st} | {last}")
        if not ok:
            fails.append(label)
    print("  targets seen by relay A:", seen_a)

    print("=== refusal: a dead SOCKS port must give 502 with a reason ===")
    br2 = start_bridge(DEAD_BRIDGE, f"127.0.0.1:{DEAD_SOCKS}")
    procs.append(br2)
    s = socket.create_connection(("127.0.0.1", DEAD_BRIDGE), timeout=CONNECT_TIMEOUT)
    s.sendall(b"CONNECT example.invalid:443 HTTP/1.1\r\nHost: example.invalid:443\r\n\r\n")
    ans = s.recv(4096)
    s.close()
    st = ans.split(b"\r\n", 1)[0].decode()
    tail = ans.split(b"\r\n\r\n", 1)[-1][:100].decode(errors="replace")
    print(f"  {st} | {tail}")
    if "502" not in st:
        fails.append("refusal was not 502")

    print("=== several egresses: failover without losing the first request ===")
    br3 = start_bridge(FO_BRIDGE, f"127.0.0.1:{DEAD_SOCKS},127.0.0.1:{SOCKS_A}",
                       ("--strategy", "fifo"))
    procs.append(br3)
    st, body = connect_and_request(FO_BRIDGE, TARGET_PORT, "localhost", "/fo")
    print(f"  first request through the dead node -> {st} | live relay saw: {seen_a[-1:]}")
    if "200" not in st or "target-ok" not in body:
        fails.append("failover lost the request")
    st2, _ = connect_and_request(FO_BRIDGE, TARGET_PORT, "localhost", "/fo2")
    print(f"  second request (node already marked) -> {st2}")
    if "200" not in st2:
        fails.append("broken after the node was marked")

    print("=== strategy hash: one destination host = one egress ===")
    br4 = start_bridge(HASH_BRIDGE, f"127.0.0.1:{SOCKS_A},127.0.0.1:{SOCKS_B}",
                       ("--strategy", "hash"))
    procs.append(br4)
    seen_a.clear()
    seen_b.clear()
    for i in range(6):
        for h in ("localhost", "127.0.0.1"):
            st, _ = connect_and_request(HASH_BRIDGE, TARGET_PORT, h, f"/h{i}")
            if "200" not in st:
                fails.append(f"hash {h}")
    on_a, on_b = set(seen_a), set(seen_b)
    print(f"  relay A: {sorted(on_a)}  relay B: {sorted(on_b)}")
    # Determinism is per destination STRING, not per relay: `localhost` and `127.0.0.1` are two
    # different strings, so §6.1's hash is allowed to put them on different egresses. The claim
    # under test is that one string never reaches two of them, and that every request landed on
    # exactly one. Counting distinct strings per relay asserts neither, and passed on the fixed
    # test-port block only because those two relay addresses hashed that way.
    seen_on: dict[str, list[str]] = {}
    for name, targets in (("A", on_a), ("B", on_b)):
        for t in targets:
            seen_on.setdefault(t, []).append(name)
    split = {t: where for t, where in seen_on.items() if len(where) > 1}
    if split:
        print(f"  destinations on more than one egress: {split}")
        fails.append("hash is not deterministic")
    if len(seen_a) + len(seen_b) != 12:
        fails.append(f"12 requests, {len(seen_a) + len(seen_b)} egress arrivals")
    if not (on_a or on_b):
        fails.append("no relay saw a target")
    st, body = raw_http(HASH_BRIDGE, "/_bridge/status")
    print(f"  /_bridge/status -> {st}")
    if "200" not in st:
        fails.append("status unavailable")
    else:
        try:
            doc = json.loads(body)
            ups = doc.get("upstreams", [])
            print(f"  strategy={doc.get('strategy')} egresses={len(ups)} "
                  f"ok={[u['ok'] for u in ups]} alive={sum(u['alive'] for u in ups)}")
            if len(ups) != 2 or doc.get("strategy") != "hash":
                fails.append("status is incomplete")
        except Exception as exc:                       # noqa: BLE001 -- reported as a failure
            fails.append(f"status is not JSON: {exc}")

    print("=== the active probe marks a dead egress before any client request ===")
    br5 = start_bridge(PROBE_BRIDGE, f"127.0.0.1:{DEAD_SOCKS}",
                       ("--probe", f"localhost:{TARGET_PORT}", "--probe-interval", "1",
                        "--fail-timeout", "30"))
    procs.append(br5)
    u = wait_status_dead(PROBE_BRIDGE, 30.0)
    print(f"  {u['addr']} alive={u['alive']} consecutive={u['consecutive']} "
          f"down_s={u['down_s']} err={u['last_error'][:48]}")
finally:
    for p in procs:
        try:
            p.terminate()
        except Exception:                              # noqa: BLE001 -- best-effort cleanup
            pass

print("\nRESULT:", "OK" if not fails else "FAILED: " + ", ".join(fails))
sys.exit(1 if fails else 0)
