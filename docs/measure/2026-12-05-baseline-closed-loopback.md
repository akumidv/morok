# C-1 · Baseline shape on closed loopback — 2026-12-05

**Question.** §2 and §21: does the deployed bridge's thread-per-connection shape really degrade under
concurrency, and can that degradation be measured without a live link? M5 scores morok against this
curve, so it has to be reproducible before there is anything to compare. If the harness could *not*
reproduce it, the motivating defect would be an assertion borrowed from the field, not a measurement.

**Regime.** Closed loopback: the harness's own dummy SOCKS5 egress and its own origin server, one
egress, no network. SUT = `bench/refbridge.py`, the frozen 1× baseline (§20). 5 levels, 6 s each,
8 MiB per tunnel, origin dribbling 16 KiB every 2 ms — the throttled regime, because the cost being
looked for is syscall round-trips per byte and a bare loopback hides them (§21 caveat 1).

**Command.**

```bash
python3 bench/measure.py --label baseline-throttled --tunnels 1,2,4,8,16 --seconds 6 \
  --origin-bytes 8388608 --origin-chunk 16384 --origin-throttle-us 2000 \
  --sut-cmd "{python} {bench}/refbridge.py --listen {proxy} --socks {socks_list}"
```

**Result.** Aggregate as a multiple of the run's own 1-tunnel level; per-tunnel median as a multiple
of its own 1-tunnel value; `200`-latency p95 as a multiple of the 4-tunnel level.

| Tunnels | Aggregate | Median tunnel | Time-to-`200` p95 | Errors |
|---|---|---|---|---|
| 1 | ×1.00 | ×1.00 | ×0.87 | 0 |
| 2 | ×2.04 | ×1.02 | ×0.34 | 0 |
| 4 | ×4.02 | ×1.00 | ×1.00 | 0 |
| 8 | **×6.51** | ×0.81 | ×2.36 | 0 |
| 16 | **×5.90** | **×0.37** | **×4.47** | 0 |

`invariant_ok: true`, `direct_connections: 0`.

**Reading.** Scaling is linear to 4 tunnels, sub-linear at 8 (×6.51 for 8 tunnels), and **negative at
16**: adding a connection removes traffic. The median tunnel keeps four fifths of its rate at 8
(×0.81) and then loses most of it at 16 (×0.37), so the collapse is not one greedy stream starving the
others — every tunnel degrades together, which is what a GIL held
across a per-byte pump predicts. Handshake latency tracks the same curve, so the degradation is
visible to a client before a single body byte moves: exactly the facade leak §7 forbids morok to have.

**Reproduction — C-1r, twice more on the repaired instrument.** The completion check (§21.1) landed
after C-1 was taken, and the harness turned out to have its own truncation bug: the dummy egress set its
sockets non-blocking and then called `sendall`, so a full buffer ended the body. C-1's own raw output
audits clean — every level delivered its whole 8 MiB body — but the finding had to be re-taken on fixed
code. Same command as C-1, two independent runs:

| Run | Aggregate at 1 / 2 / 4 / 8 / 16 tunnels | Median tunnel at 16 | Time-to-`200` p95, 4 → 16 | Delivered |
|---|---|---|---|---|
| C-1 (original) | ×1.00 / ×2.04 / ×4.02 / ×6.51 / **×5.90** | ×0.37 | ×4.5 | 100 % (audited after the fact) |
| C-1r first | ×1.00 / ×1.91 / ×3.98 / ×5.53 / **×4.98** | ×0.31 | ×8.3 | 100 %, all levels |
| C-1r second | ×1.00 / ×2.01 / ×3.96 / ×5.73 / **×5.61** | ×0.35 | ×8.5 | 100 %, all levels |

Three runs, same shape every time: linear to 4 tunnels, sub-linear at 8, **at or below the 8-tunnel
figure at 16**, median tunnel down to a third, handshake tail out by an order of magnitude. The
multiples move with the machine between runs; the sign of the 8 → 16 step did not move once. Every level
of every run reported above completed its body — which is what makes the comparison mean anything.

**Control — C-2, same binary, no throttle. VOID, and the reason is the finding.** The run that used to
justify the throttle settings:

```bash
python3 bench/measure.py --label baseline-ramp --tunnels 1,2,4,8,16 --seconds 3 \
  --origin-bytes 33554432 --egress-delay-ms 60 \
  --sut-cmd "{python} {bench}/refbridge.py --listen {proxy} --socks {socks_list}"
```

| Tunnels | Aggregate | Median tunnel | Delivered (audited) |
|---|---|---|---|
| 1 | ×1.00 | ×1.00 | 44 % |
| 2 | ×1.12 | ×0.34 | 41 % |
| 4 | ×1.03 | ×0.31 | 33 % |
| 8 | ×1.04 | ×0.14 | 33 % |
| 16 | ×1.02 | ×0.07 | 31 % |

Every level moved a third of the body it was promised, and wall times were 0.13–1.42 s of the 3 s
allowed. **That is not a flat aggregate, it is a fleet of dead connections**, and the interpretation
first written here ("one tunnel already saturates the local path, so loopback flatters the baseline")
was wrong. Two causes, both since fixed in the harness (the non-blocking relay) and neither in the
baseline (deviation 11, frozen by design):

```bash
python3 bench/measure.py --label C2b --tunnels 1,2,4,8,16 --seconds 6 --origin-bytes 2097152 \
  --sut-cmd "{python} {bench}/refbridge.py --listen {proxy} --socks {socks_list}"
```

With the relay repaired and a body a fifth the size, the unthrottled run still cannot complete:
`SHORT` at 1, 2, 4 and 16 tunnels (delivered 23 %, 58 %, 56 %, 100 %, 88 %), and the run **fails** with
`FAIL: level(s) … closed streams before … bytes per tunnel with the window still open`. So the honest
form of caveat 1 is stronger than the one it replaces: an unthrottled loopback run of the reference is
not flattering, it is unmeasurable — the aggregate it prints is a count of how fast the transfers died.
The rule in AGENTS.md §7 stands; its stated reason needs the amendment brought in chat.

**Companion runs — the correctness halves of the same instrument.**

| # | Command additions | Outcome | What it proves |
|---|---|---|---|
| C-3 *(superseded by C-3t)* | `--egresses 2 --egress-dead 1 --tunnels 2 --seconds 2 --origin-bytes 8388608`, SUT with `--strategy fifo`, **no throttle** | 0 errors, `origin 2 / egress 2`, `direct_connections: 0`, but **99.8 % delivered** | No client saw a failure at the status line — but a body was lost, so this row is evidence about deviation 11, not about failover. Its re-run with the same unthrottled settings cut both bodies to **3.6 %** inside a 15 ms window, which is how the defect shows at two tunnels. |
| C-3t | `--egresses 2 --egress-dead 1 --tunnels 2 --seconds 6 --origin-bytes 4194304 --origin-chunk 16384 --origin-throttle-us 2000`, SUT with `--strategy fifo` | 0 errors, `origin 2 / egress 2`, `direct_connections: 0`, **100 % delivered** | The failover claim worth keeping: with `fifo` every request dials the dead node first, every request pays that failover, **no client sees a failure and both bodies arrive complete**. Pre-`200` retry (§6.2) holds. Two tunnels, so its percentiles are decoration; its error count and delivered column are the evidence. |
| C-4 | `--egresses 1 --egress-dead 1 --tunnels 1 --seconds 2` | 0 bytes moved, errors `{proxy answered 502: 1}`, `direct_connections: 0` — re-taken on the fixed instrument, identical | **I1 under its hardest case**: all nodes dead produces `502`, not a socket the router did not select. |
| C-5 | `--tunnels 1,4,8 --seconds 2 --origin-bytes 8388608 --origin-chunk 16384 --origin-throttle-us 1200` | ×1.00 / ×3.86 / ×4.59, 0 errors, `direct_connections: 0`, 100 % delivered | Instrument re-check after the lint grooming of both `bench/` files: the baseline's behaviour and the harness's counters are unchanged. Short windows — not a scaling result. |

**Caveats.**

- Absolute rates of these runs are machine-local and are not committed; only multiples and counts are.
- At 1 and 2 tunnels there are too few samples for a percentile — those `200` figures are single
  observations, and the finding rests on the 4 → 8 → 16 progression.
- One egress, so C-1 says nothing about selection strategy, stickiness or §17 isolation. C-3 touches
  failover with a dead node, which is the only multi-node claim here.
- Every level of C-1 and both C-1r runs **completed its body inside the window** (wall 1.3–3.4 s of the
  6 s allowed). These are therefore work-completion rates — the time to move N × 8 MiB — not
  steady-state rates from a window that ran out. The finding is the *sign* of the 8 → 16 step, which
  holds in all three runs.
- The harness is a second process. Aggregate at 8 tunnels could in principle be harness-limited; §21
  caveat 2 tells you how to check, and C-5 (same harness, fewer tunnels, higher multiple) argues it
  is not the limit at these levels.
- These numbers describe the **baseline**. morok does not exist yet (M0 is not started), so there is
  no morok row to put here and none should be inferred.
- C-2 is void and C-2b fails by design; neither may be quoted as a throughput number. They are evidence
  about a defect, not about a rate.

**Verdict.** Two things, and the second arrived unasked with the completion check.

*Throughput.* The degradation that justifies the rewrite (§1, §2 leg A) is reproducible in a closed
harness with no network and no deployment detail, at 16 tunnels, in the throttled regime, and it
reproduced three times running. M5's job is now a comparison against a recorded curve rather than an
argument about whether the curve exists. This record does **not** establish any absolute gain, and does
not substitute for §21.1.

*Correctness.* The same instrument, made strict, shows that the reference **loses response bodies** —
its pump ends a stream when a client cannot accept bytes instantly, after `200` has been sent
(§20 deviation 11). That is a defect with a test of its own (§12.2 item 15) and it is an argument for
the rewrite that does not depend on any throughput ratio: if leg A had come out flat, this alone would
still justify not shipping the reference's pump.
