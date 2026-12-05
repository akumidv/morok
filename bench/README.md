# bench — the measurement harness

Reproducible numbers for the question in `docs/design/initial-design.md` §2: does the Rust rewrite
actually beat what it replaces under concurrency? Two files, standard library only, no network —
they run entirely on loopback against a dummy egress.

| File | What it is |
|---|---|
| `measure.py` | The instrument: spins up a dummy SOCKS5 egress and an origin server, ramps concurrent tunnels through the system under test, reports aggregate, distribution, handshake latency and the no-direct-connection check. |
| `refbridge.py` | The **1x baseline**: the reference HTTP CONNECT → SOCKS5 bridge, ported and kept faithful to the deployed original — including the thread-per-connection shape that the rewrite exists to remove. |

Both files are sanitized: no deployment ports, no real egress, no client names (AGENTS.md §1). Every
address is an argument.

## Running it

```bash
# the baseline, one egress
python3 bench/measure.py --egresses 1 --tunnels 1,2,4,8,16 --seconds 10 \
  --sut-cmd "{python} {bench}/refbridge.py --listen {proxy} --socks {socks_list}"

# the regime that actually exposes the pathology (see "Choosing the regime" below)
python3 bench/measure.py --tunnels 1,8,16 --seconds 20 \
  --origin-chunk 16384 --origin-throttle-us 2000 \
  --sut-cmd "{python} {bench}/refbridge.py --listen {proxy} --socks {socks_list}"

# two egresses, the first one dead, so every request fails over
python3 bench/measure.py --egresses 2 --egress-dead 1 --tunnels 4 --seconds 5 \
  --sut-cmd "{python} {bench}/refbridge.py --listen {proxy} --socks {socks_list} --strategy fifo"

# any other implementation that bridges CONNECT to SOCKS5
python3 bench/measure.py --sut-cmd "gost -L http://{proxy} -F socks5://{socks_a}"

# something already listening
python3 bench/measure.py --proxy 127.0.0.1:8080 --tunnels 1,8,16
```

`{proxy}` `{proxy_port}` `{socks_a}` `{socks_b}` `{socks_list}` `{origin}` `{origin_port}`
`{python}` `{bench}` are substituted into `--sut-cmd`. The SUT runs as its own process, so the
harness never shares an interpreter with it — relevant when the SUT is the Python baseline.

## What the report means

Per concurrency level:

| Field | Why it is here |
|---|---|
| `aggregate_mib_s` | the go/no-go metric (§2 compares this at 8 and 16 tunnels against the baseline) |
| `per_tunnel_p50/p95_mib_s` | a flat aggregate with a collapsed median means starvation, which the aggregate hides |
| `time_to_200_p50/p95_ms` | the facade metric: neither failover nor load may show up as handshake latency |
| `errors` | non-`200` answers and their reason, keyed by message |
| `delivered` | bytes moved ÷ bytes the level asked for. Read this before believing the rate above it |
| `incomplete_tunnels` | streams the far end cut short **inside** the window. Non-zero fails the run unless `--allow-partial`; printed as `SHORT(n)` |
| `window_limited_tunnels` | streams still healthy when the window closed. Legitimate: the aggregate is a steady-state rate, not a completion; printed as `win(n)` |
| `egress_connections` vs `origin_connections` | the difference is `direct_connections`; non-zero fails the run, because the bridge bypassed an egress (invariant I1) |

`--egress-dead` exists because the failover promise needs a repeatable dead node, and
`--egress-delay-ms` because connect latency differs between a loopback and a real path.

## Choosing the regime

On a bare loopback the baseline does not look fine, it looks *impossible to measure*. With a fast
producer its own pump hits a full client buffer, raises on the non-blocking `sendall` it arranged for,
and closes both directions — after `200` was already sent. The run then reports a high aggregate for a
body that never arrived, and every level that "finished fast" finished because a connection died
(`docs/design/initial-design.md` §20 deviation 11; the runs are C-2 and C-2b in `docs/measure/`).

`--origin-chunk` and `--origin-throttle-us` make the origin dribble, which is what a real path does, and
that is what keeps a body intact long enough to be measured. A measurement taken without throttling is
not evidence about concurrency; it is evidence about how the reference loses data.

Three things to check before believing a verdict:

1. **Harness saturation.** If aggregate flattens while the SUT's CPU is idle, the harness is the
   limit. Fewer origin threads, a smaller `--origin-bytes`, or run the harness twice.
2. **Absolute numbers need a real egress.** This harness proves relative behaviour and correctness
   invariants; it cannot tell you what a WAN path will do. The go/no-go (§12.4) is a separate run —
   `--target` mode, below, is that run, and it changes how the direct-connection check works.
3. **Compare like with like.** Same `--tunnels`, same `--seconds`, same throttle settings, same egress
   count, and same `delivered` — a level that ran its window out is not comparable with one that
   completed its body. Record the command next to the numbers.

## Measuring over a real egress

`--target <host:port>` replaces the loopback origin with a real destination reached through the
operator's live tunnel. The tunnel then carries a **verified** TLS request (`--target-path` chooses
it, `--target-bytes` bounds how much of it is read), so the harness never intercepts anything it
proxies.

```bash
python3 bench/measure.py \
  --target <host>:443 --target-path '/<download-endpoint>?bytes=33554432' --target-bytes 33554432 \
  --egress-socks 127.0.0.1:<socks-port> \
  --proxy 127.0.0.1:<bridge-port> --tunnels 1,2,4,8 --seconds 10
```

Three things differ from closed mode, and each changes how the output must be read:

- **the direct-connection check moves into the kernel.** There are no in-process counters left, so
  while the ramp runs the harness samples `ss` and reports any established socket belonging to the
  SUT whose peer is neither loopback nor the tunnel's own far end. `--egress-socks` is what makes
  that whitelist discoverable rather than typed; `--watch-pid` pins the process when the SUT was
  started by something else; `--no-watch` skips the check. When it cannot be set up — no identifiable
  SUT process, or no tunnel peer behind `--egress-socks` because the tunnel is down — the run prints
  `NOT RUN` and exits non-zero instead of counting every remote socket as a leak; and a check that
  watched a process which carried no traffic reports itself unavailable rather than clean.
- **a body cut short fails the run.** A stream that stops below `--target-bytes` *with the window still
  open* is a transfer that never happened. That is how the reference's pump defect reads
  (design §20 deviation 11), and closed mode shows it too — the harness never trusted a `200` alone. The
  row prints `SHORT(n)` and the exit code is non-zero; `--allow-partial` is there for the run that wants
  the number anyway, and it says so in the report.
- **a level that ran the window out is a different fact.** `win(n)` means the streams were healthy when
  time was called: the aggregate is a steady-state rate, not a completion. Compare levels only with the
  same `delivered`.

Absolute rates from these runs are not committed (AGENTS.md §1). Publish the shape instead: the
fraction of the requested body each level delivered, what percent of the run's own peak survives at 8
and 16 tunnels, whether time-to-`200` moved — with the command line that produced it. Recorded runs and
their verdicts live in [`docs/measure/`](../docs/measure/README.md), whose README owns the format.

## Rules for these files

- **`refbridge.py` is frozen.** Fixing its style, its IPv6 handling, its status-payload shape or
  its per-attempt timeout would silently move the goalposts. The Rust design's improvements over it
  are listed in `docs/design/initial-design.md` §20 — that table, not this file, is where a
  difference belongs. Its non-blocking `sendall` truncation **stays in**: it is deviation 11, one of
  the things being measured, and a repaired baseline stops being the reference.
- The baseline's known limitations are documented in its module docstring; keep them marked.
- Numbers of a live link stay out of the repository (AGENTS.md §1). Record a run in
  `docs/measure/` as ratios and a verdict, with the command that produced it (AGENTS.md §7).
- `--port-base` declares a range and checks it is free before binding; leaving it at `0` takes
  OS-assigned ports, which is the safer default when the machine is doing other things.
