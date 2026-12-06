# measure — recorded runs

The results of `bench/measure.py` (§21 of the design doc), kept as a record: what was measured, the
command that produced it, the shape that came out, and the verdict it supports.

Three documents touch a measurement and each owns a different half, so a number is written once:

| Owner | Owns |
|---|---|
| [`initial-design.md` §21](../design/initial-design.md) | The **method**: what the instrument does, which regime counts, what a pass means. No numbers here but the ones a reader needs to recognise the shape. |
| [`bench/README.md`](../../bench/README.md) | **How to run** it: command lines, fields, regime choice. |
| this directory | **Results**: one file per run set, with its verdict. |

## What a record must contain

In this order, because a reader who stops halfway still gets an honest fragment:

1. **Question** — the §-number or milestone the run feeds, and what would change if it came out the
   other way.
2. **Regime** — closed loopback or live egress, how many egresses, how many seconds per level, and
   the throttle settings. A throughput number without its regime is not evidence (§21 caveat 1).
3. **Command** — verbatim, with placeholders for anything identifying. Someone else must be able to
   run exactly this.
4. **Table** — normalized (see below).
5. **Reading** — what the shape says, in sentences, including the part that weakens the conclusion.
6. **Caveats** — void samples, saturated levels, one-egress limits, anything not run at all. A run
   with no caveats section is treated as unaudited.
7. **Verdict** — which claim this supports and which it does not.

## Numbers are recorded as ratios

Absolute rates from this project's test host are not committed. A live link's throughput, latency and
loss are the operator's link, not a property of the code (AGENTS.md §1), and a loopback rate is a
property of whichever machine ran it. Both make a record that a stranger cannot reproduce and should
not trust, so a record carries:

- **multiples of its own single-tunnel level** (`×6.51`), for scaling;
- **percent of its own peak level**, for where aggregate collapses;
- **`delivered` — bytes moved ÷ bytes requested — with the ending that produced it**: `cap` (the body
  arrived), `window` (streams were healthy when time was called, so the figure is a steady-state rate),
  or a cut inside the window, which is a defect and fails the run. A rate without its `delivered` is not
  a record: this directory has already had to void one table whose impressive aggregate was a count of
  dead connections;
- **sample counts and the direct-connection count**, which are counts, not measurements, and are the
  part of a live run that generalizes. If the check could not run, the record says so — `NOT RUN` is a
  result, an empty leak list over an idle process is not.

Raw run output (the JSON `--out` files, with real endpoints and absolute rates) stays outside the
working tree with the private brief. Nothing in this directory is copied from it except ratios,
counts and verdicts.

## Index

| Record | Feeds | Shape | Verdict |
|---|---|---|---|
| [2026-12-05 · closed loopback](2026-12-05-baseline-closed-loopback.md) | §2, §20 dev. 11, §21, M5 | baseline scales ×4 to 4 tunnels, sub-linearly to 8, and **at or below** its 8-tunnel figure at 16 — three independent runs agree; the unthrottled control is **void** | pathology reproduced, plus a correctness finding the check surfaced: the reference truncates response bodies (§20 dev. 11) |
| [2026-12-05 · live egress](2026-12-05-baseline-live-egress.md) | §2 leg A, §21.1, M5 | L-2 supersedes L-1: on a real link the median tunnel keeps ×0.17–×0.28 of its single-stream rate at 8 tunnels while aggregate sits flat, `direct_connections: 0` over 171 and 181 kernel samples, and no stream was cut in eight levels | I1 confirmed on a real path; **the live leg does not rank implementations** — it handed byte-identical code a ×1.5 gap, so ranking is the closed throttled regime's job. Its `delivered` column divides by a flag, not by the target's `Content-Length` (§21.1, owed) |
| [2026-12-05 · two nodes, one path](2026-12-05-two-nodes-one-path.md) | §6.2, §12.2 items 3/9, §15.4, §27 P2 | a second `ssh -D` on the same host: `fifo` left the healthy second node at **0 connections**, a dead node stayed `alive: true` until dialled, and forcing it first cost the client **nothing** (0 errors, I1 green over 36 samples); two busy tunnels lifted the 4-tunnel aggregate **×1.45–×1.49**, one idle tunnel lifted nothing | failover and per-node policy measured on a real path; **path independence not touched**, and part of L-2's plateau is now attributable to a single forward's capacity |

No record here is about another implementation: **`gost` has never been run through the harness** — the
command in §21 is an example of the adapter, not a measurement. A gost column belongs in the M5 run and
must not be quoted before it is produced.
