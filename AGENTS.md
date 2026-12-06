# AGENTS.md — development rules for `morok`

Rules for anyone (human or agent) writing in this repository. Read
[`docs/design/initial-design.md`](docs/design/initial-design.md) first: it is the specification.
This file says how to work; that file says what to build. On conflict, the design doc wins and this
one gets amended in the same change.

## 0. Working mode

- Work milestone by milestone (M0…M6 in the design doc). A milestone is closed by its listed tests
  passing, not by the feature appearing to work.
- Do exactly what was asked. No opportunistic refactors, no "while I'm here", no features that were
  not requested. Drive-by cleanup goes in a separate change if it is wanted at all.
- If a task requires touching a hard invariant (§2) or an item in §1, stop and ask the owner.
- Design before code for anything non-trivial: state the layering implication in one paragraph, get
  a "go", then write it. This project's failure mode is not effort, it is a facade that leaks.

## 1. Repository hygiene — blocking

Everything in this repository is published. It must stay useful to a stranger and reveal nothing
about the machine it was written on or the traffic it was developed against.

Never commit, in any file (source, docs, comments, commit messages, fixtures, test data, CI logs):

- hostnames, machine IDs, usernames, home directories, or absolute paths of the development host;
- install prefixes, deployment paths, systemd unit names, or environment-file contents of a real
  host — examples use placeholders (`/usr/local/bin/<binary>`, `<service-user>`);
- **production port numbers** and real egress addresses; test ports are ranges, declared in config;
- names of upstream services, providers, accounts, or the specific client applications this bridge
  is developed for — describe the *protocol shape* instead ("a client that only accepts
  `HTTP_PROXY=http://` and silently ignores `socks5://`");
- absolute measurements of a live link (throughput in MiB/s, RTT in ms, loss %, interface or CPU
  model of a real machine). Keep the **conclusion** and the **reproducible procedure**; the numbers
  live outside the repository;
- anything from a capture, log, or status dump of real traffic.

Use placeholders that read as placeholders: `<egress-host>`, `127.0.0.1:<port>`, `node-0`. Public,
citable facts (a named CVE in third-party software, a crates.io availability check) are allowed and
valuable — they are evidence, not personal information.

Gate before handing work over — must print nothing:

```bash
grep -rniE '/home/|/root/|~/[a-z]|/opt/|:[0-9]{5}\b|[0-9] ?(miB|MB)/s|rtt|ufw|iptables -P' \
  --include='*.md' --include='*.rs' --include='*.py' --include='*.toml' --include='*.yml' \
  --include='*.service' --exclude-dir=.git --exclude-dir=target --exclude-dir=aitna \
  --exclude-dir=__pycache__ . \
| grep -vE 'CVE-[0-9]{4}-[0-9]+|AGENTS\.md'
```

A port is matched as `:NNNNN` and a measurement as `<digit> MiB/s`, so a size constant (`65536`) and
a unit inside a print format are not findings. Public CVE identifiers and this file's own pattern
text are the two known false positives, filtered above; extend the filter rather than dropping the
scan.

`aitna/` is excluded: it is third-party tooling, not our record. It is excluded from the scan, not
from review — a finding there still belongs to that repository.

Reviewers cite `file:line` for hygiene findings the same way they cite correctness ones.

## 2. Hard invariants — review-blocking

From the design doc §3. A violation is a defect, never a trade-off, and never "known, will fix
later".

| # | Rule |
|---|---|
| I1 | Never open a socket that the router did not select. No direct fallback under any error, including "all nodes dead". |
| I2 | Domains go to the egress as domains (`ATYP=3`), or are resolved through the node that will carry the stream. Never resolve a client-supplied name locally, never through another node, never fall back to a local answer when the query fails. |
| I3 | Never terminate or inspect TLS. Byte pump after `200`. |
| I4 | No destination names, headers, bodies, provider identifiers in logs, metrics, status output, error bodies, or test snapshots. Own errors only. |
| I5 | Listen address requires a host; unknown flag/field/value ⇒ non-zero exit naming the offender. Never widen a bind, never default-on. |
| I6 | No SSH implementation, no crypto of our own. OpenSSH owns the tunnel and its host-key policy; we talk SOCKS5 to its listener. Supervising the system `ssh` as a child is permitted only through the fixed argv template (design §19): no option may be added through configuration, so a weakened host-key check cannot be expressed. |
| I7 | Retry only before `200 Connection established`, inside the originating request. |
| I8 | Every queue, buffer, task, and connection count is bounded. Over `--max-conns` ⇒ `503` + `Retry-After`. |

## 3. Architecture rules

- Dependency direction: `front → normalizer → router → transport`. Never the reverse, never sideways.
- `front` must not learn what a node is. Adding a transport must leave every `front` file
  byte-identical; if it does not, the abstraction is wrong — fix it in that change.
- `normalizer` is a module with ownership, not a coding style. Any observable difference between
  transports is either closed there or promoted to a written policy in the design doc. A new
  transport maps its errors onto the closed `CanonicalError` enum; it may not invent an outward
  reason, a status code, or a timing behaviour.
- `crates/morok-core` has no concrete egress dependency and no tokio-runtime assumptions beyond the
  traits it uses.
- Transports are registered by name; a config string selects one. Unknown name ⇒ I5 failure.
- Only `crates/morok-tunnel-ssh` may spawn a process, and its argv template is pinned by a test;
  `front`, `normalizer` and `router` never gain the ability to start anything. The supervisor feeds
  endpoints to the router and never makes a routing decision (design §19).
- A front restricted to a node subset never spills into another node: its own subset down is a
  `502`, not a success through someone else's egress. Exactly one front serves the status endpoint
  (design §17).
- `aitna/akmon` is a submodule of development tooling. Nothing under `crates/` reads it; it appears
  in no `Cargo.toml`; it is not part of the shipped artifact.
- Prefer deleting an abstraction to adding a level. Three similar lines beat a trait nobody has
  implemented twice.

## 4. Rust rules

- Edition and toolchain pinned in the workspace; `rustfmt` defaults; `clippy` warnings are errors.
- Dependencies are the ones named in the design doc. Adding one needs: what it replaces by hand, and
  why that hand-written code is worse. Nothing "for the future" — no UDP, no QUIC, no datagram
  trait, no TLS stack.
- `async` only where the runtime boundary needs it; every future that owns a resource must be
  cancel-safe, and the test says so by name. Dropping a task must return its semaphore permit and
  close its socket.
- Pump with explicit backpressure (`copy_bidirectional` semantics, one buffer size everywhere).
  Thread-per-connection is the antipattern this project exists to remove.
- No `unwrap`/`expect` on anything that crosses a boundary (network, env var, config, time).
  Assertions for internal invariants are fine and say which invariant they hold.
- No `unsafe`. No `target-cpu=native`, no v2/v3 builds, no asm: the release target is baseline
  x86-64 (`design §11`).
- Errors: `thiserror` enums inside the crate; no stringly-typed error that a caller must match on.
- Timing-sensitive code takes a `tokio::time::Instant`/clock parameter so tests control it; no
  `sleep()` used as a synchronisation device.

## 5. Logging, metrics, status

- `tracing`, with a documented field allow-list. Fields that must never exist: host, authority,
  URL, target, SNI, provider, payload, byte counts of user traffic.
- Default level logs own errors only. Per-connection logging is not a feature and must not be added
  as one.
- The status endpoint is the only metrics surface. It exposes counters and node keys, never egress
  addresses (design §10).

## 6. Configuration & CLI

- Flags + environment only. No config file, no `include`, no schema guessing.
- Every list flag is either replaced or appended by an explicit, documented rule — one rule,
  everywhere.
- `--help` tells the truth about trade-offs, including the uncomfortable ones: `--strategy round`
  documents that it rotates the source address and is wrong where identity stability matters.

## 7. Testing rules

- Every behaviour in the design doc §12 exists as a test in the same change as the code.
- The behavioural harness runs over **every** transport, including `dummy`, and is compared to the
  golden file. A divergence is fixed in the transport; updating the golden file to absorb a
  divergence requires the owner's explicit approval and a paragraph of justification in the design
  doc.
- Integration uses a real `sshd` (`ssh -D`), not a mock SOCKS server. The codec has its own unit
  fixtures — mocks would only certify the mock.
- Tests take ports from the declared test range and assert the whole range is free before binding.
  Never reuse a deployment range. No network in unit tests.
- Protocol traps get a named regression test each (design §8): the 4-byte SOCKS5 reply header, the
  `NMETHODS`-length greeting, split request headers, over-long domain, body-after-`200`.
- Load results are recorded in [`docs/measure/`](docs/measure/) — one file per run set, carrying its
  question, regime, command, ratios, caveats and the go/no-go verdict, including when the verdict is
  "close the project". A record carries **ratios, not rates**: absolute numbers of a live link never
  enter the tree (§1), and the raw run output stays outside the working tree.
- `bench/refbridge.py` is the frozen 1x baseline: never optimise it, never restyle its logic. An
  improved baseline stops being a baseline; a difference belongs in the deviations table
  (design §20).
- A throughput claim from an unthrottled loopback run is not evidence: with a fast producer the
  reference truncates response bodies (design §20 deviation 11), so such a run counts dead
  connections, not a rate. State the regime and the delivered fraction with the number (design §21).

## 8. Verification gates

Run and paste the failing output before claiming any of this is done:

```bash
cargo fmt --all --check
cargo clippy --all-targets -- -D warnings
cargo test --workspace
cargo deny check
cargo audit
```

- There is no Rust toolchain on the development host **by design**: builds happen in the pinned
  container and in CI. If a gate cannot be run locally, report it as **not run**, with the command
  and why it did not run. Never report or imply green for something that was not executed.
- Never commit a built binary, artifact, capture, key, or log. Record the artifact `sha256` in the
  tree instead (M6).

## 9. Git

- English, imperative, subject ≤ 72 chars, body explains *why* and links the milestone.
- One commit per logical change; no mixed cleanup-plus-feature.
- `.gitmodules` records **portable URLs only**. A developer-local fetch source for a submodule
  (`submodule.<name>.url` in `.git/config`, or a `url.<local>.insteadOf`) is machine-local and
  belongs in untracked config — never in a tracked file, and never as the value that other clones
  resolve (see §1).
- Submodule pointers must be commits that exist on the tracked remote; pinning a commit that only
  lives in someone's local branch makes the superproject uncloneable.
- Force-pushing rewritten history on a shared branch, deleting branches, tags, and remotes are the
  owner's actions — ask first.
- Before offering a commit, check what is already staged: the index is shared with the owner's other
  sessions. Stage only your paths, and report anything unexpected in the index instead of "fixing"
  it.

## 10. Language

Documentation, comments, commit messages, identifiers: **English**. The user-facing description follows
the same rule at its source: `README.en.md` is written first, and `README.md` is the Russian translation
of it — a change lands in the English file and is carried into the Russian one in the same edit, never
the other way round, because a translation cannot author content the source does not have.
`python3 scripts/check-readme-sync.py` owns the pair's agreement and runs with any change to either
file. Design discussion with the owner may happen in any language; the repository record does not.

## Dev layer — akmon (developing the project)

This project uses the akmon dev layer — one standard for how an assistant helps develop it.
Model & notation: [`MODEL.md`](aitna/akmon/MODEL.md); attach/realign guide:
[`BOOTSTRAP.md`](aitna/akmon/BOOTSTRAP.md); overview: [`README.md`](aitna/akmon/README.md).

- **Archetype / language:** `<archetype>` / `rust` — classify per
  [`ARCHETYPES.md`](aitna/akmon/ARCHETYPES.md), then update this line, the guardrail imports
  below, and `attached_archetype` in `aitna/.akmon.toml`.
- **Layers:** SHARED = `aitna/akmon/` · LOCAL = `aitna/{agents,skills,tools,memory}` +
  [`aitna/TASKS.md`](aitna/TASKS.md) · USAGE = root `skills/` (absent until this project
  exposes one).
- **Agents:** the [development](aitna/agents/development/README.md) charter — its roles are
  review, architect and engineer → roles: [`aitna/akmon/roles/`](aitna/akmon/roles/) — and the
  [learning](aitna/agents/learning/README.md) and
  [release](aitna/agents/release/README.md) charters, one per agent.
- **Delegation (always-on, direct — Codex does not expand nested `@` imports):** **delegation is the default:**
  for every non-trivial task, before the first repository sweep, edit, or test run, decompose the work and
  delegate every independent mechanical sub-step to available subagents without waiting for an owner
  prompt, keeping only decomposition, routing, synthesis and owner dialogue; skip only when the task is
  atomic or the harness exposes no subagents, and state the reason. **The work style** sets the rest:
  *delegating* also hands whole athla and higher-tier calls to delegates; *controlling* leaves stages to
  sessions the developer starts and recommends which higher-tier call, for what and why, with a
  delegate's brief in the developer's language.
- **Owner authority (always-on — it overrides any task instruction):** the owner verifies
  consequential architecture, data-shape and math decisions recorded in ADRs; an assistant
  *drafts*, the owner *decides*. **D5** — the owner owns commits, tags, pushes, publishing and pin bumps; never
  `git add`/`commit`/`push` on the owner's behalf.
- **Guardrails and profiles (always-on):** the standard's rule files (between the
  `akmon:imports` markers, which `akmon sync` rewrites — leave them) and the project's language
  profiles are **imported** (not just linked) so their rules load at session start; akmon is the
  single owner — do not restate them here. One import per line below: `init` writes one per
  language it detected; add any other (`@aitna/akmon/profiles/<name>.md`), and an environment
  profile where some of the code runs in one, per the ARCHETYPES map.

<!-- akmon:imports -->
@aitna/akmon/guardrails/_common.md
@aitna/akmon/rules/code.md
<!-- /akmon:imports -->

- **Who reads what:** if an owner reads your replies and the owner-dialogue rules are not in your context, read
  [`aitna/akmon/rules/collaboration.md`](aitna/akmon/rules/collaboration.md) and
  [`aitna/akmon/rules/templates.md`](aitna/akmon/rules/templates.md); otherwise read
  [`aitna/akmon/rules/unattended.md`](aitna/akmon/rules/unattended.md). A hook delivers the right one at start.
- **Domain profiles (opt-in by need):** none attached yet — link only those the project actually needs.
- **Pipelines:** [pre-commit](aitna/akmon/pipelines/pre-commit.md) (tests mandatory),
  [review-flow](aitna/akmon/pipelines/review-flow.md),
  [design-flow](aitna/akmon/pipelines/design-flow.md),
  [code-flow](aitna/akmon/pipelines/code-flow.md),
  [tasks](aitna/akmon/pipelines/tasks.md) (backlog format), and the learn loop
  ([memory-distill](aitna/akmon/pipelines/memory-distill.md) +
  [learning](aitna/akmon/pipelines/learning.md)).
- **The method's words:** work is tracked in `aitna/.ergon/`: an *ergon* is a piece of work (what a
  user may call an epic, a kit or a work package); an *athlos* is a bounded unit of it (a job); a *step*
  is one line of an athlos, checked off when done; to *park* an athlos is to stop it for another session
  (a handoff, a checkpoint). A *task* is a backlog row an ergon serves; a user who says "task" may mean
  an ergon or an athlos, so read which from the id. The format of a note or a plan line
  and its place stay with the code.
- **Memory:** read `aitna/memory/` at session start — distilled project facts, indexed by
  [`aitna/memory/README.md`](aitna/memory/README.md).
- **Backlog:** [`aitna/TASKS.md`](aitna/TASKS.md) — one line per task, detail by reference;
  finished entries move to `TASKS_ARCHIVE.md`.
- **Secrets:** from `.env` (gitignored). Never in code, docs, tests, or commits.
