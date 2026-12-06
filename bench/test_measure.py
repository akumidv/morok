#!/usr/bin/env python3
"""Named regressions for how one tunnel's body ends and what its byte count means (§21.1).

    python3 bench/test_measure.py                                  # assertions on the working copy
    MOROK_MEASURE_PATH=/tmp/head-measure.py python3 bench/test_measure.py --report

``--report`` prints what a copy of the instrument actually does instead of asserting, which is how a
difference is shown rather than described. Every scenario is served by a scripted origin behind a
CONNECT-answering fake proxy on OS-assigned ports: no network, no deployment port, nothing to collide
with.

The cases divide deliberately. Three are shared with the previous version of the instrument on purpose —
"announced a body, sent part of it, hung up", "window expired while bytes still arrive", and "a body with
no announced size" — because re-asserting them is what stops the new logic from breaking verdicts that
were already right. The rest are where the versions differ: a target answering something other than
``200``, a stream going quiet inside its window, an upstream reset mid-body, and the completion gate over
each of them.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import os
import select
import socket
import struct
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_MODULE = HERE / "measure.py"

DECLARED = 1_000_000
PARTIAL = 936_000          # the 93.6 % shape recorded as L-2b level 1
NOT_FOUND_BODY = 8_812     # the body size that a mistyped target path once returned
SPOOLE_BEFORE_RESET = 900_000
RESET = struct.pack("ii", 1, 0)   # SO_LINGER on, zero timeout: RST rather than FIN

ORIGIN_HEAD = object()     # sentinel: substitute the declared-length head at send time


def load_module(path: str):
    """Import one copy of the instrument under its own name, so two copies can be compared."""
    spec = importlib.util.spec_from_file_location("measure_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["measure_under_test"] = module
    spec.loader.exec_module(module)
    return module


def ok_head() -> bytes:
    return (b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: "
            + str(DECLARED).encode() + b"\r\n\r\n")


def reset(sock: socket.socket) -> None:
    """Kill a socket with an RST so the peer sees an error, not a clean end."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, RESET)
    sock.close()


class FakeOrigin:
    """One connection, one scripted body. ``how`` picks the failure the scenario is about."""

    def __init__(self, how: str, head: bytes = ORIGIN_HEAD, window: float = 5.0) -> None:
        self.how = how
        self.window = window
        self.head = ok_head() if head is ORIGIN_HEAD else head
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._answer, args=(conn,), daemon=True).start()

    def _answer(self, conn: socket.socket) -> None:
        try:
            while b"\r\n\r\n" not in conn.recv(4096):
                pass
            conn.sendall(self.head)
            if self.how == "complete":
                conn.sendall(b"x" * DECLARED)
                self._finish(conn)
            elif self.how in ("short", "quiet", "reset", "halfclose"):
                conn.sendall(b"x" * PARTIAL)
                if self.how == "quiet":
                    # Stay open and silent well past the window: no FIN, or the scenario would test a
                    # close instead of a stall.
                    time.sleep(6.0)
                elif self.how == "reset":
                    time.sleep(0.3)
                    reset(conn)            # the target dies mid-body
                else:
                    conn.shutdown(socket.SHUT_WR)   # FIN, like a proxy closing its write side
                    time.sleep(2.0)                  # ... while the connection itself stays open
            elif self.how == "hiccup":
                # A silence longer than any stall bound, then recovery, and the window closes while the
                # stream is still alive. This is the shape a live 8 s freeze of the carrying process
                # produced: a hole in the middle, a completed body at the end. A verdict read off the
                # run's longest gap calls that a stop; read off the silence in force at the deadline it
                # is what it was, a rate with a hole in it.
                silence = max(1.0, 0.2 * self.window) + 1.0
                conn.sendall(b"x" * 400_000)
                time.sleep(silence)
                trickle_until = time.monotonic() + (self.window - silence - 0.3)
                while time.monotonic() < trickle_until:
                    conn.sendall(b"x" * 20_000)
                    time.sleep(0.1)
                time.sleep(5.0)            # hold it open, no FIN: the deadline must be what ends it
            elif self.how == "slow":
                # Arriving right up to the deadline, so "still healthy at the end" is a fact of this
                # scenario and not a race against the stall bound: a test that flakes on scheduling
                # teaches nothing about either.
                stop_at = time.monotonic() + self.window - 0.15
                while time.monotonic() < stop_at:     # no byte cap: capping it ends the arrival early
                    conn.sendall(b"x" * 20_000)      # and the scenario would then be a stall, truly
                    time.sleep(0.1)
                time.sleep(5.0)            # hold the stream open past the deadline, no FIN
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                conn.close()

    @staticmethod
    def _finish(conn: socket.socket) -> None:
        """Half-close, then let the reader catch up: closing with unread data sends an RST."""
        with contextlib.suppress(OSError):
            conn.shutdown(socket.SHUT_WR)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                if not conn.recv(65536):
                    break
            except OSError:
                break

    def stop(self) -> None:
        with contextlib.suppress(OSError):
            self.listener.close()


class FakeProxy:
    """A bridge: answers CONNECT with 200, then splices the tunnel to the origin.

    ``dies`` models the case the harness saw on a live tunnel — the egress side going away while the
    client still sits inside its measurement window.
    """

    def __init__(self, origin_port: int, *, dies: bool = False) -> None:
        self.origin_port = origin_port
        self.dies = dies
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._tunnel, args=(client,), daemon=True).start()

    def _tunnel(self, client: socket.socket) -> None:
        up = None
        try:
            while b"\r\n\r\n" not in client.recv(4096):
                pass
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            up = socket.create_connection(("127.0.0.1", self.origin_port), timeout=10)
            up.sendall(b"GET /stream HTTP/1.1\r\nHost: origin.test\r\n\r\n")
            client.settimeout(20.0)
            up.settimeout(20.0)
            self._splice(client, up)
        except OSError:
            pass
        finally:
            for sock in (client, up):
                if sock is not None:
                    with contextlib.suppress(OSError):
                        sock.close()

    def _splice(self, client: socket.socket, up: socket.socket) -> None:
        """Relay origin→client, optionally resetting the client mid-body like a dying egress."""
        forwarded = 0
        while True:
            ready, _, _ = select.select([up], [], [], 20.0)
            if not ready:
                return
            data = up.recv(65536)
            if not data:
                with contextlib.suppress(OSError):
                    client.shutdown(socket.SHUT_WR)   # the tunnel ends by FIN, as a real one would
                return
            forwarded += len(data)
            if self.dies and forwarded >= SPOOLE_BEFORE_RESET:
                reset(client)
                return
            client.sendall(data)

    def stop(self) -> None:
        with contextlib.suppress(OSError):
            self.listener.close()


def legacy_level(outcome, wall: float) -> dict:
    """Reduce like the instrument used to, for copies that have no summarize_level() yet.

    Only the fields the completion gate reads are rebuilt, and from the outcome's own ``ended`` — so
    this describes an old module's behaviour without pretending to be its code.
    """
    declared = getattr(outcome, "declared", None)
    expected = declared if declared is not None else DECLARED
    ended = outcome.ended
    return {
        "tunnels": 1,
        "wall_sec": round(wall, 3),
        "bytes": outcome.bytes,
        "expected_bytes": expected,
        "expected_source": "declared" if declared is not None else "asserted",
        "delivered": round(outcome.bytes / expected, 4) if expected else None,
        "incomplete_tunnels": int(not outcome.error and ended == "eof"),
        "stalled_tunnels": int(not outcome.error and ended == "window-stalled"),
        "window_limited_tunnels": int(not outcome.error and ended
                                      in ("window", "window-live", "window-stalled")),
        "errors": {outcome.error: 1} if outcome.error else {},
    }


def run_case(module, how: str, seconds: float, head: bytes = ORIGIN_HEAD, *,
             dies: bool = False):
    """One tunnel through the instrument's own open_tunnel(), with its level summary attached."""
    origin = FakeOrigin(how, head, window=seconds)
    proxy = FakeProxy(origin.port, dies=dies)
    try:
        began = time.monotonic()
        outcome = module.open_tunnel(module.Endpoint("127.0.0.1", proxy.port),
                                     module.Endpoint("origin.test", 80),
                                     seconds, threading.Event(), None)
        wall = max(time.monotonic() - began, 1e-9)
        reducer = getattr(module, "summarize_level", None)
        level = reducer([outcome], wall, 1, DECLARED) if reducer else legacy_level(outcome, wall)
        return outcome, level, wall
    finally:
        proxy.stop()
        origin.stop()


def completion_verdict(module, level: dict, *, allow_partial: bool) -> bool:
    """Run the instrument's own completion gate over a single-level report, silently."""
    env = argparse.Namespace(tunnel_bytes=DECLARED)
    args = argparse.Namespace(allow_partial=allow_partial)
    probe = getattr(module, "check_completion", None)
    if probe is None:
        return True
    parameters = probe.__code__.co_argcount
    report = {"levels": [level]}
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            return bool(probe(*([env] if parameters == 3 else []), report, args))
        except TypeError:                # an older gate with a different shape: judge what we can
            return bool(probe(report, args))


def not_found_head() -> bytes:
    return (b"HTTP/1.1 404 Not Found\r\nContent-Length: " + str(NOT_FOUND_BODY).encode()
            + b"\r\n\r\n")


def unannounced_head() -> bytes:
    return b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"


# name, how, seconds, head, dies, shared-with-old-version, expectation, wanted, strict verdict
CASES = (
    ("complete body", "complete", 5.0, ORIGIN_HEAD, False, True,
     lambda o, row: o.ended == "cap" and o.bytes == DECLARED, "cap", True),
    ("cut and hung up (L-1b shape)", "short", 5.0, ORIGIN_HEAD, False, True,
     lambda o, row: o.ended == "eof" and o.bytes == PARTIAL, "eof", False),
    ("target answered 404", "short", 3.0, not_found_head(), False, False,
     lambda o, row: bool(o.error) and "404" in o.error and not row["incomplete_tunnels"],
     "an error naming 404", False),
    ("went quiet inside window", "quiet", 3.0, ORIGIN_HEAD, False, False,
     lambda o, row: o.ended == "window-stalled", "window-stalled", False),
    ("hiccup, then recovered", "hiccup", 4.0, ORIGIN_HEAD, False, False,
     lambda o, row: (o.ended == "window-live" and o.max_gap_ms >= 1000.0
                     and o.final_gap_ms < 1000.0),
     "window-live, with the hole left in the report as jitter", True),
    ("window expired while still arriving", "slow", 3.0, ORIGIN_HEAD, False, True,
     lambda o, row: o.ended in ("window", "window-live"), "window or window-live", True),
    ("unknown body size", "short", 3.0, unannounced_head(), False, True,
     lambda o, row: getattr(o, "declared", 0) is None, "declared is None", False),
    ("tunnel reset mid-body", "short", 4.0, ORIGIN_HEAD, True, False,
     lambda o, row: bool(o.error) and "reset" in str(o.error).lower() and o.bytes > 0,
     "an error that still reports the bytes moved", False),
    ("half-close FIN mid-body", "halfclose", 5.0, ORIGIN_HEAD, False, False,
     lambda o, row: o.ended == "eof" and o.bytes >= PARTIAL,
     "eof with the bytes that did arrive counted", False),
)


def main(argv: list[str]) -> int:
    path = os.environ.get("MOROK_MEASURE_PATH", str(DEFAULT_MODULE))
    module = load_module(path)
    reporting = "--report" in argv
    print(f"module: {path}\n")
    failures = []
    for name, how, seconds, head, dies, shared, expect, wanted, strict in CASES:
        try:
            outcome, level, wall = run_case(module, how, seconds, head, dies=dies)
        except Exception as exc:  # noqa: BLE001 -- a crash in the instrument is itself the finding
            print(f"FAIL {name:36} raised {type(exc).__name__}: {exc}")
            failures.append(name)
            continue
        passed = bool(expect(outcome, level))
        verdict = completion_verdict(module, level, allow_partial=False)
        lenient = completion_verdict(module, level, allow_partial=True)
        gate_ok = verdict == strict
        mark = "ok  " if passed and gate_ok else "FAIL"
        print(f"{mark} {name:36} ended={outcome.ended!s:15} bytes={outcome.bytes:>8} "
              f"declared={getattr(outcome, 'declared', 'n/a')!s:>9} "
              f"gap={getattr(outcome, 'max_gap_ms', -1):>7.0f}/{getattr(outcome, 'final_gap_ms', -1):>7.0f}ms "
              f"wall={wall:5.2f}s "
              f"strict={verdict} lenient={lenient} err={outcome.error or ''}")
        if reporting:
            kind = "shared with the previous version" if shared else "new semantics"
            print(f"     {kind:31} → expected here: {wanted}; strict verdict {strict}")
        if (not passed or not gate_ok) and not reporting:
            failures.append(name)
    if reporting:
        print("\n(nothing asserted; --report describes what this module does)")
        return 0
    if failures:
        print(f"\n{len(failures)} of {len(CASES)} cases wrong: {', '.join(failures)}")
        return 1
    print(f"\nall {len(CASES)} cases behave as §21.1 requires")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
