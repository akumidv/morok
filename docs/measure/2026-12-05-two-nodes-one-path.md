# N · Two nodes on one path — what a second egress endpoint actually measures (2026-12-05)

**Question.** The live record (L-2) says a second tunnel became available and calls it node mechanics
rather than path independence. That sentence was an assertion about a capability, not a measurement, so this
run set spends it: with two real SOCKS endpoints on one host, which multi-node behaviours become observable
over a real tunnel, which stay invisible, and what does the second tunnel do to the aggregate that L-2
recorded on one?

**Regime.** Live egress, staging only. Two SOCKS5 endpoints, both `ssh -D` forwards to the **same** host —
verified: both exit at one identical public address, while a direct connection from this machine exits at a
third. The SUT is `bench/refbridge.py` started by hand on a staging loopback port, never the production
listener and never its port. 4 levels, 2 or 4 tunnels, 8 s each, 32 MiB requested per tunnel. The second
endpoint in one run points at a loopback port nothing listens on, which is how a dead node is produced
without touching anything real.

**Commands.** `<socks-a>`/`<socks-b>` are the two forwards, `<dead-port>` is an unbound loopback port,
`<staging-port>` is a port this repository never names (§1). The bridge is started by hand so its per-node
counters can be read either side of the run:

```bash
python3 bench/refbridge.py --listen 127.0.0.1:<staging-port> \
  --socks 127.0.0.1:<socks-a>,127.0.0.1:<socks-b> --strategy fifo --max-fails 1 --fail-timeout 60 &

python3 bench/measure.py --label N1-two-nodes --proxy 127.0.0.1:<staging-port> \
  --target <download-host>:443 --target-path '/<download-endpoint>?bytes=33554432' \
  --target-bytes 33554432 --tunnels 2 --seconds 8 --allow-partial \
  --egress-socks 127.0.0.1:<socks-a> --egress-socks 127.0.0.1:<socks-b> --watch-pid <staging-pid>
```

N2 repeats it with `--strategy round` and `--tunnels 4`; N3 with `--socks <socks-a>,<dead-port> --strategy
fifo`; N4 with the two arguments **swapped**, so the dead endpoint is dialled first. The second endpoint is
raised and dropped by `scripts/staging-tunnel.sh start|stop|status`, which installs nothing and refuses to
bind a port another process holds.

**Result.** Per-node counters are the bridge's own `/_bridge/status`, read before and after each run;
`client` is what the harness saw; handshake is each run's time-to-`200` p50 as a multiple of N1's.

| Run | Strategy | Node order | Node A | Node B | Client errors | Handshake p50 | Direct sockets |
|---|---|---|---|---|---|---|---|
| N1 | `fifo` | live, live | ok 2 | **ok 0** | 0 | ×1.00 | 0 (35 samples) |
| N2 | `round` | live, live | ok 2 | ok 2 | 0 | ×1.50 | 0 (35 samples) |
| N3 | `fifo` | live, **dead** | ok 2 | **never dialled** — `fails 0`, `alive true` | 0 | ×0.93 | 0 (36 samples) |
| N4 | `fifo` | **dead**, live | ok 2 | fails 2, `alive false`, `consecutive 2`, refused | **0** | ×0.95 | 0 (36 samples) |

Aggregate at 4 tunnels (N2), as a multiple of the single-node live runs of L-2 at the same level:
**×1.49 against the deployed chain, ×1.45 against the sanitized port.** At 2 tunnels, where `fifo` kept
everything on one node, N1 came in at ×0.97 and ×0.82 of those same two levels.

**Reading.**

- **Two endpoints are not two lanes.** With `fifo` and both nodes healthy, the second node carried **zero**
  connections: the strategy tries the first alive endpoint and never reaches the rest. So "the host now has
  two egresses" buys nothing on its own, and a test that wants both busy has to rotate (`round`) or name one
  dead. Any claim of the form "load was spread across nodes" therefore needs the per-node counter, not a
  passing connection count — the harness alone would have reported a clean run either way.
- **A dead node is invisible until it is dialled.** N3 is the null: the second endpoint refused everything,
  and because the deployed policy runs with active probing off, its state stayed `alive: true` and its
  failure counter stayed at zero. The bridge was not wrong — nothing asked it — but a status document read
  after such a run says "two healthy nodes" while one of them is unusable. Availability claims must name
  which node was tried.
- **Failover over a real tunnel is client-invisible, and now measured rather than inferred.** N4 put the
  dead endpoint first, so every request paid the refusal and retried inside the same request: 2 refuses,
  node marked dead after `max-fails 1`, 2 tunnels served by the live node, **0 client errors**, handshake
  p50 at ×0.95 of the all-healthy run — no queueing cost visible — and I1 green with 0 direct sockets over
  36 samples. This is §6.2 and §12.2 item 8 on a real path, where C-3t before it was loopback only.
- **The single-node live curve was limited by the tunnel, not by the path** — the finding that changes how
  L-2 should be read. Adding a second tunnel to the *same* egress host raised the 4-tunnel aggregate by
  ×1.49 and ×1.45 over the two L-2 chains at that level. A destination-side bottleneck would not move.
  And the control came from this same set for free: N1, which had two tunnels configured but used only one
  because `fifo` never reached the second, gained nothing (×0.97, ×0.82 — it did not improve at all). The
  gain appears exactly when the second tunnel carries bytes, which is what "one `ssh -D` forward caps a
  node's capacity" predicts and what "the link is the limit" does not. Two bounds on it: one sample per
  configuration, and live spread on this path measured at ×13 for an identical 1 MiB request, so the
  multiplier needs A/B/A before it is quotable as a number. The direction, if it survives, is a fact about
  the deployment rather than about morok, and it belongs to §15.4's question.

**Caveats.**

1. **Every `delivered` figure here is an assertion, not a completion.** All four runs used
   `--allow-partial`, because a 32 MiB body does not fit an 8 s window on this path and the divisor is still
   `--target-bytes`: the instrument does not read the target's `Content-Length` (§21.1, owed). Reported
   fractions of 52–64 % with `win` therefore mean "the window ended", and these runs make **no** completion
   claim. What they do prove is per-node counting and socket provenance, neither of which depends on the
   divisor.
2. **One path.** Both endpoints exit at the same address, so nothing here speaks to §15.1 or §15.4's actual
   question, which is a second *network*. The pair measures mechanics.
3. **The SUT is the frozen baseline**, so what `fifo` and `round` mean here is the reference's policy, not
   morok's. Transferring to morok is the method and the assertions, and the §17 front-isolation case still
   waits for an implementation that has fronts (§27, P1).
4. **Staging ports only**, chosen at the command line; the production listener was neither bound nor
   restarted, and the production tunnel's pid was untouched throughout.
5. Raw `--out` JSON — target, endpoints, ports, absolute rates — lives outside the tree with the private
   brief (N1–N4 under `measurements/2026-12-05-live2/`), as §1 requires.

## Correction, after the instrument was fixed the same evening

N1–N4 were taken with the instrument as it stood at commit `94dd042`, which had two defects that bear on
what those runs may be used for. Both were found while this record was being challenged, not before it, so
the challenge is what produced them.

- **The byte counts included the target's response head.** The old `_drain` added every received byte to
  the tunnel's count and never read the head, so each tunnel was inflated by one header: measured at 84 B
  against the harness's own origin and ≈1.5 KiB against the live HTTPS target (the whole response head on
  that connection, including the `200 Connection established` line, is 1577 B). Against a 32 MiB body that
  is under 0.005 %, so aggregate and per-tunnel **rates** in N1–N4 stand as recorded. What does not stand is
  any reading of `delivered` as completion: 100 % could have meant "the full body minus 1.5 KiB, plus the
  header".
- **`window` could not exclude a stalled stream.** The old loop asked the clock only after a chunk arrived
  or the peer closed, so a stream that stopped below its announced size and stayed silent looked the same as
  a stream still receiving. `window-stalled` did not exist. The comparison is now pinned by
  `bench/test_measure.py`, which runs against any copy of the instrument:

  | Case | Old module | Fixed module |
  |---|---|---|
  | full body, then close | `eof`, counted with the head | `cap`, counted exactly |
  | partial body, then close | `eof` | `eof` (unchanged — this case was already caught) |
  | partial body, then silence | `eof`, or `window` depending on socket timing | `window-stalled` |
  | target answers `404` | `eof`, no error recorded | an error naming 404 |
  | upstream reset mid-body | **error, 0 bytes counted, verdict pass** | error, 848 119 B counted, **verdict fail** |
  | half-close FIN mid-body | `eof` with the head in the count | `eof` with the body bytes counted |

  The reset row is the one that matters most: a level whose tunnel was killed mid-body used to exit **zero**,
  because an errored tunnel failed nothing. The completion gate now refuses errored levels, levels with a
  stalled stream, and levels whose divisor the target never announced.

**Consequently.** The *node* claims of this record stand — they rest on per-node counters read from the
bridge, not on byte accounting: `fifo` put 0 connections on a healthy second node (N1), `round` split 2/2
(N2), a node never dialled stayed `alive: true` (N3), and the dead-first run failed over with 0 client errors
and 0 direct sockets (N4). The *completeness* claims do not, and none were made beyond `delivered` fractions,
which are now superseded by N5 below.

**N5 — the first live level measured by the fixed instrument.** Same two endpoints, `round`, 2 tunnels,
10 s, no `--allow-partial`:

```
2 tunnels   delivered 100.0% of 67108864B declared   errors 0   direct 0   win 0   stall 0
```

The divisor came from the target's own `Content-Length` (2 × 33554432), the level completed inside its
window, and I1 held. Aggregate was ×1.54 of the single-node N1 level at the same concurrency.

**One thing N5 did not explain, left open on purpose.** With `--strategy round` and two live nodes, N5
recorded `ok 2` on the first endpoint and `ok 0` on the second, while N2 with the same strategy and four
tunnels recorded 2/2. Either the baseline's rotation is not the strict alternation its name suggests, or the
sampling of `/_bridge/status` missed a connection that had already been released. This is unresolved, it is
about the frozen baseline rather than about morok, and until it is understood no claim in this project may
rest on `round` distributing evenly — which is now also an assertion the P2 stage has to test rather than
inherit.
**Verdict.** A second endpoint on the same host is worth having and is not worth the claim usually attached
to it. It converts three design statements from assertion into measurement — failover with a real refusal
and a real mark-dead (N4), per-node policy being observable rather than assumed (N1, N2), and I1 holding
with more than one egress in play — and it exposes two facts nobody had written down: `fifo` leaves a healthy
second node idle, and a node that is never dialled never looks dead. It does not touch §15.1 or §15.4, and
it retroactively narrows L-2: part of the plateau recorded there is the capacity of one `ssh -D` forward,
which M5 must not book as a property of the link.
