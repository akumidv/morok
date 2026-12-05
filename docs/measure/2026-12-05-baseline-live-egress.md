# Live egress · reference curve over a real path — 2026-12-05 (L-1, re-run L-2)

**Question.** §2 leg A and §21.1: does the closed-harness degradation survive on a real path, and what
does the invariant check look like when there are no in-process counters left? The answer becomes the
curve M5 is scored against, so it is recorded before there is a morok to compare with.

**Regime.** Live egress: one real SOCKS5 endpoint behind one SSH tunnel, reached through a real
bridge. The target is a public download endpoint served over TLS; the tunnel carries a **verified**
TLS request with real SNI (I3 — the harness intercepts nothing). 10 s per level, 32 MiB body cap per
tunnel, levels 1/2/4/8, two chains run **sequentially** so they never share the link:

- **L-1a** — the deployed reference bridge, measured as `--proxy` (a thing already listening).
- **L-1b** — `bench/refbridge.py`, the sanitized 1× baseline, launched by the harness against the
  same SOCKS endpoint.

**Commands.** Ports and the target are placeholders; the shape is what generalizes (AGENTS.md §1).

```bash
python3 bench/measure.py --label A-deployed --proxy 127.0.0.1:<bridge-port> \
  --target <download-host>:443 --target-path '/<download-endpoint>?bytes=33554432' \
  --target-bytes 33554432 --egress-socks 127.0.0.1:<socks-port> --tunnels 1,2,4,8 --seconds 10

python3 bench/measure.py --label B-port \
  --target <download-host>:443 --target-path '/<download-endpoint>?bytes=33554432' \
  --target-bytes 33554432 --egress-socks 127.0.0.1:<socks-port> --tunnels 1,2,4,8 --seconds 10 \
  --sut-cmd "{python} {bench}/refbridge.py --listen {proxy} --socks {socks_list}"
```

**Result.** `Delivered` is the fraction of the requested body the level moved inside its window —
100 % means every tunnel finished, less means the window ran out. `Aggregate` is the percent of that
chain's own best level. `200` is the handshake median as a multiple of the chain's 2-tunnel level.

L-1a — deployed bridge. Peak at 4 tunnels. `check: host-sockets`, 130 samples, `direct_connections: 0`.

| Tunnels | Delivered | Aggregate | Time-to-`200` | Errors |
|---|---|---|---|---|
| 1 | 100 % | 34 % | ×0.64 | 0 |
| 2 | 100 % | 94 % | ×1.00 | 0 |
| 4 | 100 % | 100 % | ×0.99 | 0 |
| 8 | **42 %** | **66 %** | ×0.98 | 0 |

L-1b — sanitized baseline. Peak at 2 tunnels. 125 samples, `direct_connections: 0`.

| Tunnels | Delivered | Aggregate | Time-to-`200` | Errors |
|---|---|---|---|---|
| 1 | 0.8 % *(void, see caveats)* | — | — | 0 |
| 2 | 100 % | 100 % | ×1.00 | 0 |
| 4 | **60 %** | 79 % | ×1.04 | 0 |
| 8 | **21 %** | **55 %** | **×1.99** | 0 |

**Reading.**

- The pathology is not a loopback artifact. Both chains peak and then fall while concurrency rises, and
  both stop being able to finish the work they were given: the deployed bridge finished 32 MiB per
  tunnel at 1, 2 and 4 tunnels and managed 42 % at 8; the sanitized baseline finished only at 2
  tunnels and managed 21 % at 8.
- The fall is below the peak, not merely a plateau, which is what separates "the link is full" from
  "the bridge is costing bytes". A saturated link would hold aggregate flat; it does not remove
  traffic.
- L-1b shows the §7 facade leak on a real path: **time-to-`200` doubles at 8 tunnels** while the same
  chain is flat at 2 and 4. Load becomes handshake latency. L-1a's handshake latency does not move at
  any level, so the two chains differ in *how* they degrade, not whether they do.
- I1 held on a real path with a kernel-side check: no established socket of either SUT ever had a peer
  outside loopback and the tunnel's own far end — 0 findings in 130 and 125 samples. `--egress-socks`
  made that whitelist discovered, not typed.

**Caveats — all four bound what may be concluded.**

1. **Void sample, cause still open.** L-1b level 1 ended after 0.4 s with a `200` and 0.8 % of the
   body. It was first read as a slow TLS handshake, then — once the completion check existed — as
   §20 deviation 11. **The re-run below withdraws that second reading**: across eight levels of the same
   chain on the same link, not one stream was cut (`incomplete_tunnels: 0` everywhere). Deviation 11 is
   a fast-producer phenomenon — the closed unthrottled run triggers it on every level — and a link
   paced by the path rather than by the process does not fill a send buffer. So the sample is one
   unreproduced observation, the level stays void, and its run is normalized to its **peak level**
   rather than to 1 tunnel.
2. **One egress, and still only one available.** Nothing here speaks to failover, stickiness across
   nodes, or the §17 isolation rule. §15.2 has since been decided — the egress count is not
   predetermined — but the host carries **one** tunnel definition, so the re-run could not add a second
   exit either. Until a second one exists, C-3t and C-6 in the closed record are the only failover
   evidence this project has, and §15.1 and §15.4 stay open on measurement, not on decision.
3. **L-1a and L-1b are not a fair A/B against each other.** Different processes, different lifetimes
   (one long-running and warm, one started by the harness seconds before its first level), windows
   about a minute apart on a shared link. The ordering of the two curves is suggestive. A parity claim
   needs A/B/A repetition on the same command line — which is precisely what M5 will do, because by
   then there will be three chains rather than two and they will all be started the same way. **L-2
   found this caveat too mild** and its second bullet says why: on a link shared with live clients the
   ordering is not suggestive at all.
4. **Absolute rates are not committed** (AGENTS.md §1): the raw `--out` JSON, which holds the target,
   the endpoints and MiB/s, stays outside the working tree with the private brief.

**The gap this run exposed is closed, and it changed the reading of one level.** `bench/measure.py` used
to accept a `200` as success; it now separates *cap* (the body arrived), *window* (streams still healthy
when the time was called) and *eof* (cut short inside the window, which fails the run). Auditing this
record against that rule: every level whose `delivered` is under 100 % ran its full 10 s window
(`wall_sec` 10.5–10.8), so those are steady-state rates and the shape claims above stand. The one
exception is L-1b level 1 at 0.4 s — a cut, not a rate.

## L-2 · The owed re-run, on the repaired instrument

Same day, later evening, same two command lines plus `--watch-pid` on the deployed chain. Before the
numbers, a correction that matters more than they do: **the chain was never down.** The attempt that
printed `NOT RUN` aimed at the loopback port recorded in L-1 above; the deployed bridge has since been
moved to a different port, so the refusal was a stale argument in my command line, not an outage. The
rule that run exercised — a down chain prints `NOT RUN` rather than counting every socket of the SUT as
a leak — is still worth having; it just was not needed today, and a record that claimed an outage would
have been wrong.

L-2a — deployed bridge, `check: host-sockets`, 171 samples, `direct_connections: 0`, exit 0.

| Tunnels | Delivered | Aggregate | Median tunnel | Time-to-`200` | Errors |
|---|---|---|---|---|---|
| 1 | 100 % | ×1.00 | ×1.00 | ×0.19 | 0 |
| 2 | 81.7 % `win` | ×1.34 | ×0.64 | ×0.39 | 0 |
| 4 | 44.6 % `win` | ×1.41 | ×0.37 | ×1.00 | 0 |
| 8 | 22.3 % `win` | ×1.39 | **×0.17** | ×1.03 | 0 |

L-2b — sanitized baseline, harness-launched on the same SOCKS endpoint, 181 samples,
`direct_connections: 0`, exit 0.

| Tunnels | Delivered | Aggregate | Median tunnel | Time-to-`200` | Errors |
|---|---|---|---|---|---|
| 1 | 93.6 % `win` | ×1.00 | ×1.00 | ×0.21 | 0 |
| 2 | 95.4 % `win` | ×2.03 | ×0.97 | ×0.30 | 0 |
| 4 | 45.5 % `win` | ×1.87 | ×0.47 | ×1.00 | 0 |
| 8 | 26.2 % `win` | ×2.12 | **×0.28** | ×1.08 | 0 |

- **These are rates, not completions, and the instrument now says so.** Only L-2a level 1 finished its
  body; every other level had its window expire with streams healthy (`win`), and **no stream was cut**
  in eight levels — the `eof` case, which would have failed the run, did not occur on a live path.
- **The live leg cannot rank implementations, and this run demonstrates it with a contradiction.**
  L-2b came out ×1.33–×1.53 above L-2a at every level above one — between two programs whose sources are
  byte-for-byte identical (§20 records the comparison). A gap that size between identical code belongs to
  the regime, not the software: the deployed bridge is an **in-service** process, and its own status
  endpoint reported a tunnel that this harness did not open while it was being measured, whereas the
  harness-launched process was dedicated. Scheduling was ruled out first (no niceness, no CPU quota or
  weight difference between the two). Caveat 3 understated the problem: on a shared link carrying real
  clients, the A/B ordering is not suggestive, it is meaningless.
- **What the live leg does establish is unchanged and survives:** I1 on a real path — zero sockets
  outside loopback and the tunnel's own far end, over 171 and 181 kernel samples with the egress peer
  discovered rather than typed — and the per-tunnel collapse with handshake queueing, the median tunnel
  holding a fifth to a quarter of its single-stream rate at 8 tunnels while aggregate sits flat. That is
  §7's facade leak observed on a real link, in a regime where neither process bottlenecked at one tunnel.
- **The strict check caught a wrong command line before it caught a bridge.** With a mistyped target
  path, the run reported `delivered 0.0 %` and `SHORT` at every level and exited non-zero, instead of
  printing a confident aggregate three orders of magnitude below the same chain's working figure. Its
  wording is still imprecise — the instrument reads bytes and never the response status line, so a `404`
  with a short body is named a truncated body rather than a wrong target. That is an open harness gap,
  recorded here rather than fixed quietly mid-measurement.

L-2 supersedes L-1 as the reference curve for M5 (L-1b level 1 is void and L-1's A/B ordering is now
known to be confounded). What is still owed is not a re-run of this pair but a **second egress**, which
the host does not yet carry; until it exists, §15.1 and §15.4 close on measurement rather than decision.

**Verdict.** §2 leg A's premise is confirmed on a real path by three independent runs of two chains, and
so is §7's premise that a thread-per-connection bridge leaks load into handshake latency. Ranking one
implementation against another is **not** on offer from the live leg — L-2 shows it producing a ×1.5
difference between identical programs — so the pass condition in §21.1 is scored in the closed throttled
regime (the companion record), and the live leg stays what it is good for: proving I1 over a real tunnel
and proving the shape is not a loopback artifact. No morok measurement exists yet and none is implied.
