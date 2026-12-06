# morok — initial design

Status: **design record, no implementation yet.** This is the base document the code is
written against; when code and this file disagree, either the code is wrong or this file must be
amended first (in the same change set, with the reason).

Provenance: the design was preceded by a private measurement brief (2026-12-04/05) comparing an
existing Python bridge and `gost` under load. That brief contains operator-local detail (host
identity, deployment ports, network path numbers) and is deliberately **not** part of this
repository. Conclusions reproduced here are the durable ones; each claim is tagged:

| Tag | Meaning |
|---|---|
| `MEASURED` | Established by a benchmark or an incident. Absolute numbers of the test environment are not recorded here; the reproducible procedure is in §12. |
| `DECIDED` | A design decision. Reversible, but only by amending this file. |
| `ASSUMED` | Working belief that a milestone must confirm. Treat as false until confirmed. |

---

## 1. Problem

A useful class of HTTP clients can be pointed at a proxy **only** in the HTTP CONNECT form
(`HTTP_PROXY=http://…`). Some of them accept a `socks5://` value in the same variable and then
**ignore it silently and connect directly** — which is strictly worse than an error, because the
egress address changes with no signal to the user or the client.

Available egresses, on the other hand, are usually handed out as **SOCKS5 listeners** by an
external tunnel process. The two shapes do not meet.

A bridge is therefore needed. Bridges that already exist share three properties that motivated a
rewrite:

1. `MEASURED` A per-connection-thread implementation degrades badly under many simultaneous
   long-lived tunnels (aggregate throughput drops as concurrency rises past ~8), which is exactly
   the operating point of an agent workload.
2. `MEASURED` Existing implementations leak the internals: log lines carrying the destination
   name and byte counts per connection, per-backend error texts, and observable latency
   differences between "node was healthy" and "node had been marked dead and we retried".
3. `MEASURED` A configuration parser that accepts unknown fields can bind a listener on an
   unintended address/port instead of failing — on a host without a packet filter that is an
   exposure, not a cosmetic bug.

## 2. Goal, non-goals, success criterion

**Goal.** One static daemon: a loopback HTTP CONNECT proxy in front of one or more SOCKS5
egresses, which is (a) never direct — no socket opens outside the router's selection, the single
exception being a bypass rule that says so (§15.10), (b) resilient to an egress dying, (c) whose
observable behaviour does not depend on which egress is in use.

**(c) is the actual design contribution.** The name means "a delusion that hides the true
nature": the facade is one thing, the path behind it is another, and the client must not be able
to tell. That is not a side effect of tidy layering — it is an explicit layer (§7).

Egress addresses are a scarce, identity-bearing resource: the address a given destination leaves
from must be **stable**, must **never** silently fall back to the host's own address, and must not
be inferable from outside the machine.

**Non-goals.**
- Not an anonymity tool, not anti-DPI, not traffic obfuscation. `DECIDED`: no feature may claim
  or imply either.
- Not a bandwidth multiplier. `MEASURED` Throughput is bounded by the network path between the
  egress and its peer; neither a faster language nor more parallel tunnels raises it. Parallelism
  buys **availability**, and must be sold as availability.
- Not a TLS termination point, not an HTTP cache, not a rewrite proxy.
- Not an SSH client (§13, §19). It **does** supervise the external `ssh` processes that provide the
  tunnels — which is a responsibility, not a protocol implementation.

**Success criterion (go/no-go).** `DECIDED` Two independent legs, both measured, neither inferred
from the other:

- **Leg A — throughput.** The rewrite sustains **≥ 2× the aggregate** of the reference bridge
  (`bench/refbridge.py`) at 8–16 simultaneous long-lived tunnels, at the same latency, in the
  throttled regime that actually stresses the per-syscall cost (§21), and cross-checked against a
  real egress (§12.4).
- **Leg B — capability.** Every invariant I1–I8 holds under the §12 suite, and the three things the
  reference does not do are proven to work: fronts with hard isolation (§17), resolution through
  the egress (§18), and supervision of the tunnel processes (§19) — including the facade metric,
  that time-to-`200` does not stretch under failover or load.

The owner settled the relationship between the legs on 2026-12-05 (§15.7): **A is sufficient, not
necessary.** A passes → ship. A misses but B passes → ship, and this file plus `README.md` record
the measured shortfall and the reason the capabilities carry the project. Both miss → close, with
the reason in `README.md`.

No milestone may be marked done on "it works": the harness is part of M5, not an afterthought, and a
gate that was not run is reported as not run.

## 3. Hard invariants

Violation of any of these is a defect, not a trade-off, and blocks review regardless of what the
change otherwise delivers.

| # | Invariant | Consequence if broken |
|---|---|---|
| **I1** | **Never go direct.** If no egress is usable, answer `502` with a per-node reason. A silent fallback to a direct connection is prohibited at the type level: no code path may open a TCP socket that has not been chosen by the router. The direct route exists solely as a *selection* made by an operator-declared bypass match (§23, and §15.10 for the default), never as a reaction to a failure. | Unnoticed change of egress identity. |
| **I2** | **Resolution happens beyond the egress.** A domain target is forwarded as a domain (`ATYP=3`), or resolved by a query issued *through the node that will carry the stream* (§18). morok never resolves a client-supplied name locally, and never falls back to a local answer. | Name leakage; also defeats the purpose of the egress. |
| **I3** | **Terminate nothing.** Byte pump only. No TLS interception, no HTTP rewriting above the CONNECT handshake. | Breaks client certificate pinning and authenticated sessions in ways we cannot observe. |
| **I4** | **Log nothing useful.** No destination names, no headers, no payload, no provider identifiers — in logs, metrics, or the status endpoint. Own errors only. | Creates a local record of who the user talked to. |
| **I5** | **Bind exactly what was asked.** Host is mandatory in every listen address; a bare `:port` is an error. Unknown flag, unknown field, unknown value → exit non-zero with a message. Never widen, never default-on. | Fail-open exposure. |
| **I6** | **No SSH implementation in the binary.** Tunnels and host-key policy belong to an external, audited implementation; morok speaks SOCKS5 to its listener. Supervising that implementation as a child process is permitted, under the argv guardrail of §19. `MEASURED` A well-known bridge shipped this as `gost`'s CVE-2024-39223 (critical, host-key check disabled by design, no fixed release) — an SSH client with a disable-able key check inside a binary that holds access to the user's accounts is strictly worse than two processes. | Remote auth bypass in a privileged path. |
| **I7** | **Retry only before `200 Connection established`,** inside the same client request. After Established there is no such thing as a retry — only a broken stream. | Duplicate delivery of real requests. |
| **I8** | **Bounded everything.** Connection count, per-connection buffers, header size, node attempt count, pending probes. Over the connection limit → `503` + `Retry-After`, never "spawn another task". | fd exhaustion / OOM at the moment when the daemon is still responsible for answering. |

## 4. Vocabulary

| Term | Meaning |
|---|---|
| **front** | A named listener speaking a client-facing protocol (v1: HTTP CONNECT + the status endpoint), bound to a subset of nodes (§17). Produces a normalised request; knows nothing about what a node *is*. |
| **node** | One configured egress: a SOCKS5 server address plus its health state and its stable internal key. |
| **transport** | The mechanism that turns a `Destination` into a duplex stream through a node. v1: `socks5`, plus `dummy` for tests. |
| **router** | Node choice and ordering: strategy, health counters, probe, pre-Established retry loop. |
| **normalizer** | The layer that makes backends indistinguishable: canonical errors, one wait budget, one disconnect and buffering policy. |
| **destination / target** | What the client asked for: `Domain(host, port)` or `Ip(addr, port)`, kept tagged. The distinction is load-bearing — it is how I2 is enforced. |
| **tunnel** | One established, in-progress byte pump (client ⇄ morok ⇄ node ⇄ target). |

## 5. Architecture

```
 client (HTTP proxy env)                 morok                                egress
 ────────────────────────                ───────                               ──────
 CONNECT api.example.com:443 ───────► front ──► normalizer ──► router ──► transport ──► node A ──► target
 HTTP/1.1 200 Connection established ◄──────◄ (canonical) ◄───┬────────◄── (socks5) ◄── node B
                      │                                        │
                      │                                   probe ──► per-node bare CONNECT
                      ▼
                 [opaque byte pump, both directions, backpressure, half-close]
```

Dependency direction is strictly left→right in the diagram: `front → normalizer → router →
transport`. Nothing on the left of a crate boundary imports a concrete transport.

### 5.1 Crates

```
morok/                     cargo workspace
├── crates/morok/          binary: CLI parsing, config validation, runtime bootstrap, signals
├── crates/morok-core/     Destination, canonical error enum, normalizer, HTTP parser,
│                          SOCKS5 codec, node state machine, fronts, traits, status snapshot types
├── crates/morok-transport-socks5/  Transport impl over the core codec (TCP and unix endpoints)
├── crates/morok-transport-dummy/   echo/park/split transport for the behavioural harness
└── crates/morok-tunnel-ssh/        supervisor for externally-built tunnels (§19); owns no crypto
```
`DECIDED` Split rationale: `morok-core` must be free of any concrete egress so that a second
transport can be added without touching it, and so the codec is unit-testable against byte
fixtures with no sockets at all. The supervisor is a separate crate because it is the only
component allowed to spawn a process, which makes that capability reviewable as a unit — and it
feeds node endpoints to the router; it never decides routing itself.

### 5.2 Core interfaces

Signatures are the contract; names are stable, parameter types may be refined at M0.

```rust
/// Normalised client request. A front produces exactly one of these per request.
pub struct ConnectRequest {
    pub target: Target,          // Domain(String, u16) | Ip(IpAddr, u16)
    pub protocol: FrontProto,    // HttpConnect v1
    pub profile: ProfileId,      // reserved: which policy group applies; v1 = default
}

/// One egress path. `key` is stable across reloads and is the only identifier that may
/// ever appear in a log line or status payload.
pub struct Node { pub key: NodeKey, pub addr: SocketAddr, state: Mutex<NodeState> }

#[async_trait]
pub trait Transport: Send + Sync + 'static {
    fn name(&self) -> &'static str;
    /// Connect to `target` through `node`, giving up no later than the instant in `deadline`.
    /// Implementations must be cancel-safe: dropping the future must not leak a half-open
    /// session and must release the connection permit.
    async fn connect(&self, node: &Node, target: &Target, deadline: Instant)
        -> Result<DuplexStream, CanonicalError>;
}

/// Pumped by `copy_bidirectional`-style code with explicit backpressure.
pub trait DuplexStream: AsyncRead + AsyncWrite + Send {
    /// Shut down the write half only (peer sees FIN, not RST).
    async fn close_write(&mut self) -> Result<(), CanonicalError>;
}
```

```rust
#[derive(thiserror::Error, Debug)]
pub enum CanonicalError {          // §7: this enum is the entire outward vocabulary
    MalformedRequest,
    PortDenied(u16),
    SchemeDenied,
    Unauthorized,
    ConnectionLimit,
    EgressUnavailable(ReasonPerNode),   // → 502, one entry per candidate node
    TargetUnreachable,                  // → 502; distinct from EgressUnavailable locally,
                                        //    identical to the client
    DeadlineExceeded,
}
```

### 5.3 The layering proof

`DECIDED` A milestone that adds a transport must demonstrate that **no file under
`crates/morok-transport-dummy` required a change in `front`**: the check is that
`git diff --stat` for the front module is empty while the behavioural suite (§12.3) runs green
against the new transport. If a front file has to change, the abstraction is wrong and is fixed
then, not "later".

## 6. Node model

```
            probe ok / client retry ok
   ┌────────────────────────────────────┐
   │                                    ▼
 DEAD (t_n) ──── probe fail ────► ALIVE ◄──── first failure ──── PROBING
      ▲                              │
      └── consecutive ≥ max_fails ───┘
```

- `ALIVE` — normal candidate. `ok`, `fails`, `consecutive` counters, EWMA of connect latency
  (internal only; never exposed per-destination).
- `PROBING` — a background probe is in flight; still a routing candidate (a false-positive
  removal is more damaging than a late failover).
- `DEAD(until)` — excluded from the primary order after `--max-fails` consecutive failures, for
  `--fail-timeout` seconds. **A dead mark may never be the reason a request fails:** when every
  node is marked, the order becomes "all nodes, marked ones last", and each is tried. The mark is
  an optimisation, not an admission policy.
- Any success clears counters immediately. Counters are per node, reset on reload.

### 6.1 Selection strategies

- `hash` (default) — for each candidate node compute
  `sha256(target_host || 0x00 || node_key)` and take the **lowest digest among healthy nodes**;
  the retry order is the remaining nodes by ascending digest. Same destination → same egress for
  as long as that egress is up, which is the property I1's motivation depends on.
- `fifo` — configuration order is priority; marked-dead nodes move to the tail.
- `round` — explicit opt-in only. `DECIDED` It must be documented in `--help` as unsafe where the
  egress identity is expected to be stable, because it rotates the source address per request.

`MEASURED` Round-robin is not a throughput feature. Any "balance it" instinct must be answered
with availability, latency, or an explicit multi-account policy — not with speed.

### 6.2 Retry, budget, and what failover costs the client

All attempts for one client request share **one** deadline `--connect-deadline` (default 10 s,
`DECIDED`), not one per node. `MEASURED` A per-node timeout makes "first node was dead" visible as
a latency step of the same order as the timeout itself, which defeats §7. The budget is spent as:
attempts in strategy order, each aborted at `min(remaining_budget, per_attempt_cap)` where the cap
exists only to keep one hung node from eating the whole budget on a multi-node config.

`ASSUMED` Budget semantics are only meaningful if the connect phase is genuinely short for a live
node; M1 must record the p50/p95 connect latency to confirm the budget leaves room for at least
two attempts.

### 6.3 Probes

`--probe <host:port>` (repeatable) with `--probe-interval`: a bare TCP connect through each node
to a fixed external `host:port`, performed by the **same** `Transport::connect` code path as real
traffic — a probe with its own implementation would certify a path that production does not use.
Purpose: mark a node dead **before** a client request pays for the discovery. Probes count towards
`max-conns`. Probe targets are configured, never derived from client traffic (I4).

### 6.4 Reload

`SIGHUP` re-reads configuration and applies it by **drain**: new connections use the new node set;
live tunnels keep running on their original node until the client or peer closes them. Removing a
node mid-stream is not a reset. A reload that fails validation leaves the running configuration
untouched and reports the error — a half-applied egress set is the worst possible state.

## 7. Normalizer

`DECIDED` An explicit module, not a convention. Every divergence below is either closed here or
promoted to a documented policy; "that's how that backend behaves" is treated as a facade defect.

| Leak | Closure |
|---|---|
| Error codes and texts differ per backend (`REP` byte vs proxy status vs RST) | One canonical status table (§7.1). Backend specifics appear **only** in the local log line, never in the response body beyond the reason enum. |
| Time-to-`200` differs by an order of magnitude between a live node and a failover | Shared budget (§6.2). `ASSUMED` sufficient; M4 measures the distribution and decides whether a floor is needed. |
| Idle timeout, `TCP_NODELAY`, chunk sizes differ per leg | Single copy policy: `TCP_NODELAY` on, `SO_KEEPALIVE(30,10,3)` on, one buffer size for every leg. |
| "NXDOMAIN at the far side" vs "the tunnel is down" | Distinguished **locally**, identical **to the client** (both → `TargetUnreachable`). |
| Mid-stream break: truncated write vs RST | Half-close propagation both directions (`close_write`, I8-adjacent). RST only when the peer reset. |
| Client abort during pump | Cancel-safe shutdown; permit returned to the semaphore; no orphan task. |

### 7.1 Canonical outward responses

| Situation | Status | Body |
|---|---|---|
| CONNECT handshake, any node, any strategy | `200 Connection established` | empty |
| Malformed request / oversized header block | `400` | fixed phrase |
| First bytes are not HTTP — a TLS record on a cleartext listener, a SOCKS greeting, any first octet that cannot begin a method (§8) | `400`, immediately | fixed phrase naming the `http://` proxy URL |
| A method that is neither proxied (`CONNECT`, §8; `GET`/`HEAD`/`POST`/`PUT`/`PATCH`/`DELETE`/`OPTIONS` in cleartext, §22) nor `TRACE` | `405` | fixed phrase |
| Target port outside the enabled allow-list | `403` | fixed phrase |
| Destination matched a bypass rule whose action is `refuse` | `403` | fixed phrase |
| `--max-conns` reached | `503` + `Retry-After: 5` | fixed phrase |
| No egress could be reached | `502` | per-node reason **from the closed enum** `refused` / `timeout` / `socks-rep-0x..` / `io`, plus node keys |

`DECIDED` The reason set is closed: a transport cannot invent a new outward reason. Mapping a new
transport's error onto this enum is part of adding it. Node **keys** (opaque config labels) may
appear; egress addresses and destination names may not (§10).

## 8. Wire protocol constraints

These are known, previously-paid-for traps; the tests in §12.1 are written against each.

- SOCKS5 server reply header is **exactly 4 bytes** (`VER, REP, RSV, ATYP`); the bound address is
  read afterwards according to `ATYP`. Reading 5 bytes consumes the first address byte and then
  waits forever for data that has already been taken — observed historically as a 15-second stall
  instead of a connection.
- The client greeting is `VER(1) + NMETHODS(1) + METHODS(N)` — a length-prefixed list, not "two
  bytes and a reply". Assuming otherwise desynchronises the stream on the next message.
- No authentication in v1: advertise `NO AUTH`(0x00) only; anything else on the node is a
  `refused`-class failure for that node.
- `DOMAINNAME` length is a single byte: a target longer than 255 octets is a `MalformedRequest`,
  not a truncation.
- Client `CONNECT` may arrive in arbitrary splits; the header block terminates on an empty line;
  the request header block has a hard size cap; nothing is parsed after `200` — that stream is the
  tunnel.
- Methods: `CONNECT` per this section, cleartext absolute-form requests per §22, and nothing else;
  `TRACE` is refused. Nothing is parsed after `200`, and on the cleartext path the body is streamed,
  never buffered.
- A **TLS `ClientHello` on a cleartext listener**, which is what a proxy URL written `https://host:port`
  produces. morok never listens for TLS (I3, §9), so this is always a client misconfiguration — and the
  trap is that it looks like a bridge fault. Detection needs no TLS parser: every method this front serves
  (§8, §22) begins with an ASCII letter, as does every entry of the IANA method registry, so the **first
  octet** decides before a header is read. `0x16 0x03 …` is a TLS record header and the legacy `0x80` an
  SSLv2-compatible hello; neither can begin a method, and the record is never parsed beyond that.
  `MEASURED` 2026-12-06 against the reference contract: bytes that are not a request line never terminate
  the header block on an empty line, so the read loop waits out its 20 s request timeout
  (`bench/refbridge.py:57`, `:326-338`) and closes **without any response** — the client reports
  `Client network socket disconnected before secure TLS connection was established`, the bridge logs a bare
  `timed out` once per retry, and neither line names the cause, so the operator goes looking at the tunnel.
  The front therefore answers `400` (§7.1) on the first octet rather than after a timeout, with a body that
  states the fix: this listener is cleartext HTTP `CONNECT`, the proxy URL must use `http://`. Nothing is
  dialed and no permit is held — §23.3 puts the shape check before the router. The same rule covers a SOCKS
  greeting (`0x05`, a client pointed at this port with a `socks5://` URL) and any other first octet that
  cannot begin a method; the recognised TLS signatures log the fixed reason `tls-on-cleartext-listener`,
  everything else logs the plain malformed reason. SNI is why the bytes are not parsed further: a
  `ClientHello` carries the destination name in cleartext, and I4 forbids it in a log line — the reason and
  the front key are all that is recorded.

## 9. Configuration & CLI

`DECIDED` Flags + environment (`EnvironmentFile`-style key/value) and **no configuration file
with a guessed schema.** A file format is an invitation to accept unknown keys; I5 forbids that,
and `clap` gives unknown-argument failure for free.

```
morok --listen 127.0.0.1:PORT            # host part mandatory (I5); shorthand, see §17
      --socks [<label>@]<host:port>[,…]   # repeatable; each entry is one node
      #   <label> is an opaque node key used in logs/status/hash placement; omitted ⇒ node-<index>
      #   in configuration order; labels must be unique, a duplicate is a startup error (I5)
      --strategy hash|fifo|round         # default hash
      --max-fails <n>                    # default 1 (reference contract, §20)
      --fail-timeout <sec>               # default 60
      --probe <host:port> --probe-interval <sec>    # default interval 20
      --connect-deadline <sec>           # default 10, shared across attempts (§6.2)
      --max-conns <n>                    # default 512
      --idle-timeout <sec>               # default 3600; 0 = never
      --allow-port <port>                # repeatable; when given, anything else → 403
      --status-path <path>               # default /_bridge/status (kept for compatibility)
      --log <level>                      # own errors only (I4)

      # fronts: named listeners bound to node subsets (§17)
      --front <name>@<host:port>
      --front-nodes <name>=<label>[+<label>]
      --front-strategy|--front-allow-port|--front-idle-timeout|--front-max-conns <name>=<value>
      --admin-front <name>

      # resolution (§18)
      --dns via-egress <resolver-ip:port>          # omitted ⇒ ATYP=3, the egress resolves
      --dns-cache-size <n>                         # default 4096

      # tunnel supervision (§19)
      --tunnel <node-label>=ssh:<ssh-config-alias>[;socket=<path>][;port=<n>]
      --tunnel-start lazy|eager                    # default lazy
      --tunnel-max-restarts <n>                    # per rolling window, then parked
      --shutdown-grace <sec>                       # default 10

      # bypass and parent proxies (§23, §25)
      --bypass private|link-local|metadata|loopback  # named classes (§23.2)
      --bypass ip:<addr>|cidr:<pfx>|domain:<name>|suffix:<.ends>
      --bypass-action direct|refuse                # unqualified rule: refuse (§15.10)
      --bypass <matcher>=direct|refuse             # action for one rule; overrides a class
      --http-proxy [<label>@]<host:port>           # a parent proxy as another egress
      --http-proxy-auth <label>=<user:pass|env:VAR>
```
Environment names are inherited from the reference (`SOCKS_UPSTREAM`, `BRIDGE_STRATEGY`,
`BRIDGE_PROBE`) so an existing deployment can move across flag by flag.

Rules: every value must parse or startup fails with the offending flag named; a listen address
without a host is an error; `--socks` empty is an error (there is no "no egress" mode — that would
be I1); flags override env, env overrides defaults, one source of truth per value, no implicit
merging of lists. That last rule is paid-for: the reference declared a `None` default precisely
because an appending flag would otherwise pile an explicit egress onto one silently taken from the
environment.

Compatibility: `/_bridge/status` stays the default path because external tooling already calls it;
`/_morok/status` may be added as an alias. `DECIDED`

## 10. Observability

`GET /_bridge/status` → JSON snapshot, loopback only, no destination data:

```json
{
  "version": "…", "uptime_sec": 0,
  "tunnels": {"active": 0, "peak": 0},
  "connections": {"accepted": 0, "refused_limit": 0, "not_http": 0},
  "nodes": [{"key": "node-0", "state": "alive", "ok": 0, "fails": 0,
             "consecutive": 0, "dead_until": null, "connect_p95_ms": null,
             "last_reason": "refused"}]
}
```
`not_http` counts the streams rejected on their first octet (§8) — the operator-visible half of a proxy
URL written with the wrong scheme: it says "something is dialing this listener in another protocol", and
nothing more.
`last_reason` values come from the closed enum. Node addresses are not in the payload — the key
already maps to them in local config, and duplicating them would put the egress inventory in
whatever collects this endpoint. The same rule covers the `ssh` alias of a supervised node (§19):
it is address-shaped information and leaves the process only in the operator's own command line.
When supervision is configured, each node carries `tunnel` (`absent | starting | up | restarting |
unrecoverable`, restart count, last exit reason class) separately from `state`, which describes the
path (`alive | probing | dead`) — "the process is up" and "bytes flow" are different facts (§19).
The payload is served by one front only (§17). Metrics stay internal counters on this endpoint:
`DECIDED` no Prometheus exporter, no destination labels, no per-provider series (I4).

## 11. Runtime & delivery

- `x86_64-unknown-linux-musl`, **baseline x86-64** (never v2/v3). `MEASURED` The minimum supported
  target class has AES-NI but no AVX2; a v3 binary is an illegal instruction there. No
  `target-cpu=native`, no hand-written asm in default builds.
- Static binary: no runtime dependency on any interpreter on the target host, and materially
  smaller resident set than the thread-per-connection reference.
- Built **only** in a container image pinned by tag/digest. The operator's development host has no
  Rust toolchain and must not acquire one.
- Service installation is delivered as an **example** unit file with placeholders (no host paths):
  run as a dedicated non-privileged user, binary in a root-owned directory the service user can
  read and execute, `ExecStartPost` verifies with `ss -ltn` that the loopback port is the one
  listening (a second net around I5), and the previous bridge stays installed and untouched as the
  rollback — switching is one `systemctl stop`/`start`, never a deletion.
- Rollout rule: the reference bridge remains the fallback until M5 passes.

## 12. Testing & acceptance

No milestone is done without its tests, and no gate may be reported green without its output.

### 12.1 Unit
SOCKS5 codec against byte fixtures: every `ATYP`, the 4-byte-header trap (§8), truncated streams,
`NMETHODS` lying about list length, over-long domain, unsolicited `METHODS`. HTTP parser: split
headers, leading/trailing whitespace, oversized header block, pipelined `CONNECT`, body after
`200` must be delivered untouched. A first octet that cannot begin a method: the TLS-record signature and
the SOCKS greeting each labelled with their own reason, an unrecognised byte with the plain malformed one,
and all three answered without waiting on the header timeout (§8). Router: hash determinism, fifo
ordering, marked-dead tailing, "all dead ⇒ try all", budget split across attempts, permit release on
cancel.

### 12.2 Integration
Against a **real** `sshd` in a container, i.e. a genuine `ssh -D` SOCKS5 listener — not a mock:
1. domain target and IPv4 target; assert `ATYP=3` actually went on the wire (capture at the
   relay, not at morok);
2. dead SOCKS port → `502` with reason;
3. **failover without losing the first request** (first node dead → client still gets `200`);
4. hash determinism across restarts;
5. probe marks a dead node before any client request;
6. status endpoint returns valid JSON matching §10;
7. `--max-conns` → `503`; `--allow-port` → `403`;
8. real clients: `curl -x`, `git`, a package manager through the bridge;
9. **negative test for I1:** while the bridge is exercised with all egresses removed, a host-level
   connection accounting check before/after must show **zero** direct outbound connections. Both
   forms are implemented in `bench/measure.py` (§21): closed mode compares the in-process origin and
   egress counters, live-target mode samples the kernel's socket table for the SUT's own
   connections (§21.1). What still needs the Rust binary is the same check against a *dead* egress
   list rather than an unreachable target.
10. **front isolation:** a front restricted to one node returns `502` when that node is dead even
    though another node is healthy, and answers `405` on the status path (§17);
11. **resolution policy:** with `--dns via-egress`, the query is observed leaving through the same
    node as the subsequent stream, and the three prohibited paths of §18 are each proven absent —
    including "resolver unreachable", which must fail rather than resolve locally;
12. **supervisor:** `kill` the child mid-traffic and the next request still succeeds (restart +
    retry within budget); the argv test pins the command template; `SIGTERM` leaves no child and no
    socket file (§19).
13. **cleartext forwarding:** an absolute-form `GET` is served end to end and the upstream sees
    origin-form with the original `Host`; `Proxy-Authorization` and `Proxy-Connection` never reach the
    upstream; a `POST` with a body is written to **one** upstream attempt even when that attempt fails
    part-way (I7), asserted by counting connections, not responses; the response is byte-identical to
    what the origin sent, including its framing and an abrupt end (§22);
14. **bypass matching:** a rule for `172.16.0.0/12` matches a literal-IP target and does **not** match
    a name that happens to resolve into that range — proven by asserting no resolution was attempted at
    all (§23.1); `metadata` refuses while `private` goes direct; a bypassed destination consumes no
    connection permit (§23.3); **an unqualified ad-hoc rule refuses** — the default of §15.10 — answering
    `403` with zero sockets opened, and a declared `=direct` being the only way any socket opens outside
    the router's selection (§3, I1).
15. **the pump does not truncate:** a client that reads slowly — a small receive buffer, deliberate
    pauses between reads — still receives the announced body in full, asserted by byte count and by the
    absence of a close before the last byte. Backpressure slows the producer; it never ends a stream
    (§20 deviation 11). The test also asserts `Proxy-Authenticate` appears nowhere, since there is no
    authentication for it to satisfy (§15.3).
16. **a foreign protocol on the listener:** a real TLS `ClientHello` written to the cleartext front is
    answered `400` while its handshake is still waiting — asserted by the reply arriving before the request
    timeout would have fired, not by a wall-clock value — with zero sockets opened towards any egress and
    zero permits held (§23.3), the log carrying the fixed reason and none of the record's bytes (SNI in
    particular, I4), and the counter of §10 moved by one. The same three assertions run against a SOCKS
    greeting and against a first octet that is neither (§8).

Test ports come from one configurable range, disjoint from any deployment range, and every test
binary asserts the whole range is free before binding. `MEASURED` Colliding with a live port cost
a full debugging cycle already.

### 12.3 Behavioural harness (the §7/§5.3 instrument)
One suite, run over **each** transport, compared against a golden file of canonical
outcomes (status, response shape, latency band, close semantics). The `dummy` transport is the
"ideal backend" reference: divergences of real transports from it are the defects. Divergence =
defect, always — never a golden-file update to absorb it.

### 12.4 Load
1/2/4/8/16 simultaneous long-lived tunnels; metrics: aggregate throughput, per-tunnel p50/p95 and
time-to-`200`, side-by-side with the reference bridge on agent-shaped traffic. The closed-loop
instrument for this is `bench/measure.py` (§21) — it already reproduces the baseline's regression
at 16 tunnels and asserts the no-direct-connection invariant (C-1, record of 2026-12-05); the
real-egress run is what converts the ratio into the §2 verdict, and its reference curve is **L-2** in
the live record (L-1 is superseded: one void level, and an A/B ordering now known to be confounded).
Both are recorded in `docs/measure/`, whichever way the verdict lands.

### 12.5 CI gates
`cargo fmt --check` · `cargo clippy --all-targets -- -D warnings` · `cargo test --workspace` ·
`cargo deny check` · `cargo audit` · musl release build (container) · `sha256sum` of the artifact
recorded in the tree. Built binaries never enter git.

## 13. Out of scope, deliberately

| Excluded | Why |
|---|---|
| SSH transport inside the binary (I6) | CVE-2024-39223. Lifting the ban requires mandatory, non-disable-able host-key verification against a known-hosts file and a separate audit. |
| TLS/QUIC/HTTP3 fronts, `UDP ASSOCIATE`, chained transports | No request for them; a datagram method on the trait before a UDP front exists is speculation, and `UDP ASSOCIATE` changes the observable facade (§7) in ways this design has not costed. |
| TLS termination / MITM, "fronting", fingerprint layers | I3. Sessions in front of this bridge are authenticated end to end. |
| Prometheus/telemetry to a remote sink | I4. |
| Automatic discovery of egresses, host-key policy, key material | Not morok's to know. Tunnel *processes* it starts are now in scope (§19); the SSH protocol and everything it trusts are not. |
| A per-destination **egress-selection** engine ("route `*.example.com` to node B") | §17 gives the same user-visible power through the listener, without a policy language — and a policy language is a configuration file with a guessed schema, which I5 keeps out. §23's matchers are a different decision: they say *this destination is not proxied*, never *which egress carries it*. |
| Config file, `include`, templating | I5. |

## 14. Milestones

| # | Scope | Definition of done |
|---|---|---|
| **M0** | Workspace, crates, CI, CLI skeleton with strict validation, error enum, `dummy` transport, port-range test helper. | All §12.5 gates green in CI; `--listen :8080` and an unknown flag both fail at startup with a named reason. |
| **M1** | SOCKS5 client codec + single-node CONNECT happy path. | §12.1 codec fixtures; §12.2 items 1–2, 15 and 16 — the pump must not truncate, and a foreign protocol on the listener must be refused loudly, from the day each first exists. |
| **M2** | Nodes, strategies, health counters, probes, pre-Established retry on a shared budget, **bypass matching** (§23: matcher grammar, named classes, the declared direct path, and the one check order of §23.3). | §12.2 items 3–5, 7; router unit tests including "all dead ⇒ try all"; matcher tests proving a literal-IP rule never matches a name, that no name is ever resolved to decide a match, and that an unqualified rule refuses rather than dials (§15.10). |
| **M3** | Status endpoint, `--allow-port`, `--max-conns`, SIGHUP drain, **fronts** (§17: named listeners, node subsets, admin-front placement, per-front caps), **cleartext forwarding** (§22). | §12.2 items 6, 7, 9; reload test proving a live tunnel survives a node-set change; a test proving a restricted front `502`s instead of spilling into another node; a pinned front answering `405` on the status path; §12.2 item 13 for the cleartext mode. |
| **M4** | Normalizer extraction, `dummy` transport in CI, behavioural harness + golden file, latency-band measurement, **resolution policy** (§18). | §12.3 over `socks5` and `dummy` with an empty front diff (§5.3); every §7 row covered by at least one assertion; the three prohibited resolution paths of §18 each proven unreachable. |
| **M5** | Load harness (`bench/measure.py`), comparison with the reference implementation, **go/no-go verdict** on both legs of §2. | Done in the harness already: a level whose stream was cut short inside the window fails the run, while a level that merely ran the window out is reported as a rate (§21.1). Still owed: the §12.4 table committed in `docs/measure/` with the verdict for leg A and the §12 checklist closed for leg B; if both miss, the project closes with the reason in `README.md`. |
| **M6** | Delivery: container build script, artifact `sha256`, example unit with `ss -ltn` post-check, rollback path, install/uninstall docs. | Clean-container build reproduces the recorded `sha256`; rollback rehearsed without removing anything. |
| **M7** | **Tunnel supervision** (§19): child lifecycle, argv guardrail, unix-socket endpoints, `ssh -O check` liveness, bounded restarts, drain on reload, orphan-free shutdown. | Real `sshd` in the container: killing the child recovers the node without a client-visible error beyond latency; a unit test asserting the exact argv; `--help` and config cannot express a weakened host-key check; no orphan after `SIGTERM`. |
| **M8** | **Parent-proxy transport** (§25) — `DECIDED` §15.12, in scope. | `http-connect` passes the §12.3 behavioural harness with an empty `front` diff (§5.3); a front whose nodes are all `CONNECT`-only parents answers the canonical `path-unsupported` reason for a cleartext request instead of rerouting. |

**Pre-stages.** P0–P3 of §27 run ahead of M0 and do not renumber it. P0 audits this document, P1 builds
`pyproto/`, P2 verifies it on a staging port, and P3 *is* M0 onward with §27.4 parity added to each row's
definition of done.

`DECIDED` Nothing past M1 is designed in detail here; each milestone amends this document before
its code lands. M7 no longer waits on the M5 verdict: §15.7 was settled in favour of the capability
leg, so supervision is planned work rather than a reward for a throughput number — it runs after
M4, whose normalizer it depends on.

## 15. Open questions (owner)

1. **Is the rewrite justified before a second egress exists?** The only measured argument is the
   concurrency degradation (§1), and it has not been confirmed on real agent traffic — M5 is the
   experiment that answers it. Options: build M0–M2 and decide at M5; or run the load experiment
   against the reference implementation first, cheaply. `MEASURED` Partly answered 2026-12-05: the
   harness reproduces the degradation shape on the baseline in the throttled regime (§21), so the
   open part is whether it survives contact with a real path. `MEASURED` 2026-12-05 (same file, L-2):
   it does — on a real tunnel the median tunnel keeps a fifth to a quarter of its single-stream rate at
   eight tunnels while aggregate stays flat, in both chains. What the live run additionally established
   is a method boundary: between byte-identical programs it reported a ×1.5 gap, because one process was
   in service and the other dedicated, so **ranking belongs to the closed throttled regime and the live
   leg carries only I1 and the shape.**
2. ~~**How many egresses will actually exist?**~~ — `DECIDED` 2026-12-05: **not predetermined** — one,
   two or more, chosen when the thing is run. Consequence, and it is the binding part: fleet size is
   not a design input, so no policy earns its complexity from an assumed count. `hash`, `fifo` and
   `round` (§6.1) stay the whole policy story; nothing may hold an array sized by the node count; the
   status document, the caps and the fronts have to behave at 1 and at 16 nodes. That also leaves the
   live measurement owing a second egress (§15.4). A second tunnel on this host was measured today and
   exits at the **same** address as the first, so what is missing is an exit in another **network** — a
   capability, not a re-run (live record, caveat 2).
3. ~~**Authentication on a loopback-only listener**~~ — `DECIDED` 2026-12-05: **not planned**, so
   `--basic-auth` is removed from §9 rather than defaulted, and `407` leaves the canonical table of
   §7.1: an outcome with no way to satisfy it is a bug surface, not a feature. The security model stays
   what it was — the listener is loopback, and the machine's own access control is the boundary. Two
   things this does **not** touch: `--http-proxy-auth` (§25) is a credential morok presents *to a parent
   proxy*, which is a client-side secret, not client authentication; and the reference's stray
   `Proxy-Authenticate` header stays deleted (deviation 8).
4. **Second-path measurement** — as soon as another egress in a different network exists: if its
   path is equally the bottleneck, throughput leaves the topic entirely and availability becomes
   the only motivation. **Half-closed 2026-12-05 by the N record:** a second tunnel to the *same* egress
   host shares its source address, so it measures node mechanics over a real path, and it did — failover
   with a real refusal (0 client errors, node marked dead, I1 green over 36 samples), `fifo` leaving a
   healthy second node at zero connections, and a dead node staying `alive: true` until something dials it.
   **§17 front isolation is still not measured**, because the only bridge that could be run on staging has
   no fronts — it waits on `pyproto/` (§27, P1). Two things this item now owes: an exit in another network,
   which remains the open half; and a new question the run set raised — one `ssh -D` forward appears to cap
   a node's own capacity (a second tunnel on the same path lifted the 4-tunnel aggregate by ×1.45–×1.49,
   while a second tunnel left idle lifted nothing), so "the link is the bottleneck" has to be re-tested
   against "the tunnel is", or M5 will book a transport artifact as a property of the path.
5. ~~**License**~~ — `DECIDED` 2026-12-05: **MIT**, recorded in `LICENSE` at the repository root and
   declared as `license = "MIT"` in the workspace metadata when M0 creates it. The copyright line reads
   `the morok authors` — the least the repository can assert without publishing who ran it (§1); whoever
   holds the project replaces it deliberately, not by accident.
6. ~~**`aitna/akmon`**~~ — `DECIDED` 2026-12-05: attached as a submodule and initialised; every
   generated pointer is tracked, except the per-machine model-routing artifacts that akmon itself
   gitignores (`.claude/agents/k_*.md`, `.claude/model-routing.local.json`) and which stay out for
   the same reason §1 keeps host detail out. The record reads `attached_archetype = "service/rust"`:
   the endpoint-contract archetype of `ARCHETYPES.md`, with the Rust rules documented locally
   because the standard ships no Rust profile. `[test].runner` is the project's own
   `cargo test --workspace`, which runs in the container, never on the development host.
7. ~~**What the go/no-go measures**~~ — `DECIDED` 2026-12-05: throughput is sufficient, not necessary;
   the capability leg carries the project on its own (§2). Consequential: M7 is no longer gated
   behind M5.
8. ~~**Lint policy for `bench/`**~~ — `DECIDED` 2026-12-05 and applied: both bench files meet akmon's
   ruff profile with no blanket ignores. The frozen baseline keeps its shape and carries two
   line-level `# noqa` markers where akmon's structural metrics would otherwise force a refactor of
   code that must stay as deployed; the instrument was restructured instead.
9. ~~**Where the real-egress load run happens**~~ — `DECIDED` 2026-12-05 and done: `--target` mode
   (§21.1) measures over a live egress from the operator's own machine, with the host-level I1 check
   in place of the closed-world counters; the reference curve is recorded there and the absolute
   numbers stayed out of the repository. What that run cannot yet say anything about is a **second**
   egress, which §15.2 still owes.
10. ~~**Does I1 become "never *silently* direct"?**~~ — `DECIDED` 2026-12-05: **the default is
    `refuse`.** I1 keeps its wording in §3 unchanged — *never go direct* — and the direct route appears
    only where an operator declared it: a named class that §23.2 pins to `direct` (`private`,
    `loopback`), or one rule written `--bypass <matcher>=direct`. Consequences: the deployed chain's
    "internal ranges direct" is restored by one deliberate `--bypass private` rather than inherited; an
    ad-hoc rule with no qualifier **denies** (`403`, no socket, no resolution), so `--bypass` is also a
    deny list; and `--help` must state that a destination refused by the list is a configuration gap in
    the caller, not a network failure.
11. ~~**Is cleartext forwarding in v1?**~~ — `DECIDED` 2026-12-05: **yes, at M3.** §22 ships with v1, so
    morok can stand in for a web proxy instead of only in front of one. Consequence: §23's `metadata`
    refusal is v1 hardening, not later work — cleartext makes that address an ordinary `GET` — which is
    why M2 (bypass) precedes M3 (cleartext) in §14, and why the order in §23.3 is normative.
12. ~~**Parent-proxy transport, or an egress per chain?**~~ — `DECIDED` 2026-12-05: **in scope as M8.**
    `http-connect` (§25) is planned work, so `--http-proxy` is a promise rather than a sketch and the
    §24 composition is a flag, not manual chaining. Accepted cost: one more transport through the
    §12.3 behavioural harness, and the §25 limit — a `CONNECT`-only parent answers cleartext with
    `path-unsupported` and never reroutes through another node.

## 16. Naming

### 16.1 `morok`
From *морок* — an illusion or darkness cast over something to hide its true nature ("морочить
глаза": to show one thing and hold another in shadow). That is literally the device of this
project: an unremarkable `HTTP/1.1 200 Connection established` on loopback, and behind it an egress
choice, health state, and failover history that the consumer cannot observe and must not be able to
infer. Chosen over "invisibility": the tunnel is perfectly visible — what is substituted is the
**form**, not the presence. Secondary in-joke: *морока* also means fussing — which, per I4, is what
this bridge must not add.

Availability checked 2026-12-05: `crates.io` had no crate named `morok`, `moroki`, `morokh`,
`dmorok`, `morok-core`, `morok-bridge`, `morokd`; `pypi` and `npm` both free for `morok`. Necessary,
not sufficient — a reserved/blocked name only surfaces at `cargo publish`.

Derived names: binary `morok`, workspace `morok` with `morok-core` / `morok-transport-*`, service
unit `morok.service`, status path `/_bridge/status` (compat) with optional `/_morok/status` alias.

### 16.2 `aitna/akmon`
`aitna/` is reserved for the agent-tooling layer that will be deployed out of `akmon`; for now
`akmon` is attached as a git submodule at that path so the tooling and its rules are version-pinned
next to the code they govern. It is **not** a Rust dependency and must not appear in any `Cargo.toml`
or in the shipped binary's dependency tree. Nothing in `crates/` may read from `aitna/`.

---

*§17–§21 were added on 2026-12-05 after the deployed reference implementation had been read in
full (it had previously been known only through the measurement brief) and after three capability
requests: pinning by listener, resolution through the egress, and ownership of the tunnel
processes.*

## 17. Fronts: one listener per choice of egress

The single shared listener forces a false choice: sticky selection is good for stability, but an
operator who must send a specific destination through a specific egress had no way to say so
except by hoping the hash agreed. So the listener itself becomes the choice.

`DECIDED` A **front** is a named listener bound to a node subset. Every front is a pool; a pinned
front is a pool of one. There is no separate "pinned" code path — the same `front → normalizer →
router → transport` stack runs with a smaller candidate set, so §7 keeps covering both.

```
--front <name>@<host:port>                     # declaration; repeatable; name is opaque
--front-nodes <name>=<label>[+<label>…]        # subset; omitted ⇒ every configured node
--front-strategy <name>=hash|fifo|round        # optional per-front override
--front-allow-port <name>=<port>[+<port>]      # optional per-front override
--front-idle-timeout <name>=<sec>              # optional per-front override
--front-max-conns <name>=<n>                   # per-front cap, in addition to the global one
--admin-front <name>                           # the only front that serves the status endpoint
--listen <host:port>                           # shorthand for --front main=<host:port> + shared pool
```

Rules, all of them fail-closed (I5):

- a `<name>` in any `--front-*` override that was never declared is a startup error;
- a node `<label>` that does not exist is a startup error;
- an override key that is not in the list above is a startup error — this is how named blocks stay
  flags and never become a config file with a guessed schema;
- `--front-nodes` may name a node in more than one front (sharing is legitimate); a node in no
  front is still in the shared pool.

**Isolation.** A front restricted to a subset **never spills** into other nodes. When its own
subset is unreachable the answer is `502` with the reasons of that subset — not a success through
some other egress. That is a deliberate, documented difference from the shared front, and the one
place where §7 accepts divergent behaviour: the client chose the difference by choosing the port,
so it is a policy and not a leak.

**Status placement.** Exactly one front serves the status endpoint (`--admin-front`; default: the
first declared front). Every other front answers `405` on that path, so a pinned port cannot be
used to enumerate the fleet (§10).

**Limits.** The global `--max-conns` semaphore bounds total tunnels because the resource it
protects (fds, tasks) is process-wide. `--front-max-conns` is an *additional* cap, default off:
without it, one client hammering a pinned front can starve the shared one. This is the bounded
counter to "pinned ports are for the heavy job".

## 18. Name resolution

Default, unchanged: **the egress resolves it** — a domain is forwarded as a domain (`ATYP=3`) and
morok never touches a resolver (I2).

`--dns via-egress <resolver-ip:port>` adds one opt-in mode for the case where the far side's own
resolver is broken, slow, or policy-blocked. The resolver address is meaningful **on the far side**
and is configuration, never a discovered value.

Mechanics, per uncached name and per selected node:

1. the router picks the node that will carry the stream (selection keys on the **name**, so
   stickiness is unaffected by resolution);
2. a stream to `<resolver-ip:port>` is opened **through that same node**, using the ordinary
   transport path — resolution is a normal proxied connection, not a special socket;
3. a TCP-framed query (`RD=1`) is sent, the answer read within the request's shared budget (§6.2);
4. the reply is cached as `name → addresses`, minimum TTL, bounded by `--dns-cache-size` (default
   4096), evicted by TTL then LRU (I8); negative answers are cached at their TTL too;
5. the stream is then dialed as `ATYP=1`/`ATYP=4` through **the same node**.

Prohibited, each with a named test:

- the system resolver, `/etc/hosts`, `getaddrinfo` of a client-supplied name, direct UDP/53 — any
  of these leaks the name and breaks I2;
- resolving through node A and connecting through node B — the name would be visible to an egress
  the traffic does not use, which breaks the same promise from the other side;
- falling back to local resolution when the via-egress query fails. A failed query is an error,
  not a downgrade.

`NXDOMAIN`, `SERVFAIL`, truncation, and "the tunnel died mid-query" are distinguished **locally**
and identical **to the client** (all `TargetUnreachable`), per §7. The cost is one extra far-side
round-trip per uncached name, which is why the cache and the default matter.

Encoding: names are IDNA-encoded before the length check (the reference used Python's `idna`
codec, which is UTTS-46 — `DECIDED` morok follows IDNA2008 and says so in `--help`), and the
length is checked **after** encoding, so a punycode-expanded name over 255 octets is
`MalformedRequest`, not a truncation.

## 19. Tunnel supervision

`DECIDED` morok starts, watches, and stops the tunnel processes for nodes it is told to own. The
dominant cause of an unusable egress is a dead tunnel, and a bridge that can only report that is
half a solution — the resilience promise in §2 needs the restart.

**Amendment to I6.** The invariant prohibited an SSH *implementation* in the binary, because that
is where CVE-2024-39223 lives: a host-key check that the shipped code could not be trusted to
enforce. It still prohibits it, in these words: *no SSH implementation in-process; executing the
system `ssh` binary as a supervised child is permitted under the guardrails below.* Cryptography,
host-key policy, key material and agent access remain inside OpenSSH.

**The argv guardrail.** The child command line is built from a fixed template and nothing else:

```
ssh -N -o ControlMaster=auto -o ControlPath=<runtime-dir>/<node-key>.ctl \
    -o ExitOnForwardFailure=yes -o BatchMode=yes \
    -D <runtime-dir>/<node-key>.sock  <ssh-config-alias>
```

- there is **no option that appends `-o` values**, so nothing can inject
  `StrictHostKeyChecking=no`, `UserKnownHostsFile=/dev/null`, `-i`, `-l`, `-J`, or a proxy
  command through morok's configuration. A unit test asserts the exact argv and fails if the
  template gains a knob;
- `BatchMode=yes` means no interactive prompts. If authentication needs a passphrase the operator
  did not pre-authorise, the child exits and the node is reported `tunnel:auth-failed` — morok
  never responds by trying weaker options;
- the alias comes from the operator's `ssh_config`, which owns hostname, port, identity and
  host-key policy. morok has no view of that file and does not parse it.

**Endpoint.** A unix socket by default (`-D <path>`), because it removes the port-allocation race
entirely: no free-port dance, no collision with a deployment range, and file ownership is the
access control. `;port=<n>` selects a TCP SOCKS endpoint for peers that cannot use a socket.
`MEASURED` OpenSSH 9.6 accepts `-D /path/to.sock`; `ASSUMED` that it binds it before
authenticating — M7's first test asserts the socket exists, and if it does not, the port form
becomes the default.

**Lifecycle.** Start on demand at first selection, or eagerly with `--tunnel-start eager`;
supervise while the node is configured. Child exit ⇒ restart with exponential backoff (1 s base,
60 s cap, jittered), bounded by `--tunnel-max-restarts` per rolling window. Exceeding it parks the
node as `tunnel:unrecoverable`, which is *reported*, not silently skipped: a parked node inside a
pinned front's only subset yields `502` (§17), because inventing another egress would break I1.

**Two different liveness facts.** `ssh -O check` says the control socket is alive; `--probe` says
bytes actually flow through the tunnel. They are reported separately (`tunnel:` and `path:` state)
— conflating them is how a half-dead tunnel (process up, forward gone) becomes invisible.

**Ownership boundary.** morok signals only children it started. A node configured with `--socks` is
external: probed, never touched. Searching `ps` for "an ssh that looks like ours" and adopting or
killing it is prohibited — it would let the daemon terminate a process it does not own.

**Shutdown and reload.** `SIGHUP`: children whose node survives are untouched (drain, §6.4); a
removed node gets `ssh -O exit` and its socket is unlinked. `SIGTERM`: children are terminated,
bounded by `--shutdown-grace`, and the exit path reaps them — an orphaned tunnel after shutdown is
a defect with a test.

**Scope.** Milestone **M7**, which no longer waits on the M5 verdict (§15.7 closed: the capability leg
carries the project on its own) — it is the largest single block of new behaviour, and it is scheduled
after M4 because it feeds endpoints to the router.

## 20. Deviations from the reference contract

The baseline in `bench/refbridge.py` is a port of the deployed reference and stays as it is. Where
the Rust design deliberately differs, it is listed here rather than discovered in a diff:

| # | Reference behaviour | morok | Why |
|---|---|---|---|
| 1 | 15 s connect timeout **per attempt** | one shared `--connect-deadline` (default 10 s) across attempts (§6.2) | A per-node timeout makes failover visible as latency, which is the facade leak §7 exists to close. |
| 2 | `hash` keys on `sha256("dest|host:port")` | keys on the **node label** | Re-numbering or re-addressing an egress must not re-shuffle every destination's stickiness. |
| 3 | status JSON includes each upstream's `addr`, matched by **substring** on the request target | no addresses; exact path; one admin front (§17, §10) | Any URL containing `/_bridge/status` returning the egress inventory is both a leak and an accident waiting for a client that proxies a path like that. |
| 4 | a bare `:port` silently means `127.0.0.1` | startup error (I5) | Silent bind inference is the class of bug that ends with a public listener. |
| 5 | failed attempts were logged to stderr **with the destination** | destination never logged (I4) | That line is a local record of who the user contacted. Removed from the port, and unrepresentable in Rust. |
| 6 | IPv6 literals are sent as `ATYP=3` (only `inet_aton` is tried) | `ATYP=4` | The reference cannot reach an IPv6-named target correctly; the far side is handed `::1` as a hostname. |
| 7 | `502` body carries raw `type(exc).__name__: str(exc)` | closed reason enum + node keys (§7.1) | Free-form text from a library error is where addresses and provider names reappear. |
| 8 | `405` on a non-`CONNECT` method also sends `Proxy-Authenticate: Basic` | no `Proxy-Authenticate`, ever | A challenge the daemon cannot honour teaches clients to retry with credentials they should not send. There is no honouring it: client authentication is not planned (§15.3), so the header would be a lie in every response. |
| 9 | one listener, one shared pool | fronts (§17) | Pinning by port is the only model that gives a user "this destination, that egress" without a per-destination policy language. |
| 10 | tunnels are somebody else's problem | supervises them (§19) | Availability promise in §2. |
| 11 | **the byte pump truncates responses.** The pump sets both sockets non-blocking, then calls `sendall`; a full peer buffer raises `BlockingIOError`, the `except OSError` ends the pump, and the `finally` shuts down *both* directions — so a body stops at an arbitrary byte count **after `200` was already sent to the client**. `MEASURED` 2026-12-05, reproduced in the closed loop at a single tunnel and at every unthrottled concurrency level, by the harness's completion check (§21.1) | blocking sends, so a fast producer is slowed by a slow consumer; a stream ends on EOF, on the idle timer, or on a real error, and those three are distinguishable in the log (§7, AGENTS.md §4 "pump with explicit backpressure") | The reference's own docstring says *"sendall on a blocking socket is what applies backpressure"* — and the statement above it removes the blocking. This is silent data loss on a proxy that already promised success, and it is a correctness argument for the rewrite that does not depend on any throughput number. |
| 12 | a stream whose first octet is not HTTP — a TLS `ClientHello`, which is what a proxy URL written `https://` produces — is held for the 20 s request timeout and then closed with **no response at all**, logging `timed out` (`MEASURED` 2026-12-06: the client side of the same event reads `Client network socket disconnected before secure TLS connection was established`) | `400` on the first octet, body naming the `http://` form, one fixed reason logged, a counter moving (§8) | A stall that ends in silence is indistinguishable from a dead egress, and it sends the operator to debug the tunnel when the mistake is one character in a client's URL. The reference inherited this from its own header loop; a rewrite that reproduces it has learned nothing about why a proxy must be legible. |

**Adopted unchanged** (so a future change is a decision, not an oversight): 64 KiB pump buffer
and the 64 KiB header cap answering `431`; keepalive `30/10/3`; `--idle-timeout 3600`, `0` =
never; `--max-conns 512` as a semaphore answering `503` + `Retry-After`; `--max-fails 1` and
`--fail-timeout 60`; `--probe-interval 20`; marked-dead nodes ordered last rather than dropped;
`fifo` = configuration order; `round` = shuffle; probe = bare CONNECT through the real path; listen
backlog 128; environment names `SOCKS_UPSTREAM`, `BRIDGE_STRATEGY`, `BRIDGE_PROBE`.

## 21. The measurement harness (`bench/`)

Two files, both standard-library Python, both runnable with no network:

| File | Role |
|---|---|
| `bench/refbridge.py` | The **1x baseline**: the reference bridge, kept faithful *including* the thread-per-connection shape that motivates the rewrite. It is never to be optimised — an improved baseline stops being a baseline. |
| `bench/measure.py` | The instrument: a dummy SOCKS5 egress and an origin server, a ramp of concurrent tunnels, and a SUT adapter so the baseline, the Rust daemon, or any third-party bridge is measured by the same code. |

```bash
# baseline, one egress
bench/measure.py --sut-cmd "{python} {bench}/refbridge.py --listen {proxy} --socks {socks_list}"

# two egresses, first dead: failover must be invisible except as added latency
bench/measure.py --egresses 2 --egress-dead 1 --tunnels 4 --seconds 10 \
  --sut-cmd "{python} {bench}/refbridge.py --listen {proxy} --socks {socks_list} --strategy fifo"

# an external implementation, by its own command line
bench/measure.py --sut-cmd "gost -L http://{proxy} -F socks5://{socks_a}"
```

Substitutions: `{proxy}`, `{proxy_port}`, `{socks_a}`, `{socks_b}`, `{socks_list}`, `{origin}`,
`{origin_port}`, `{target}`, `{python}`, `{bench}`. Knobs: `--egress-delay-ms` (connect latency),
`--origin-chunk` + `--origin-throttle-us` (slow-link regime), `--egress-dead` (failover),
`--tunnels`, `--seconds`, `--port-base` (declared range, checked free first), `--out`, and
`--allow-partial` (report streams that were cut short instead of failing the run; §21.1).

### 21.1 Live-target mode — the real-egress version of the same measurement

`--target <host:port>` replaces the loopback origin with a real destination behind the operator's
real egress; `--target-path` and `--target-bytes` bound what leaves the machine. The tunnel then
carries a verified TLS request (`ssl.create_default_context()`, real SNI) — the harness never
intercepts, per I3 — and the two closed-world counters are replaced by a **host-level check**: while
the ramp runs, `ss` is sampled every 0.2 s and any established socket owned by the SUT whose peer is
neither loopback nor a peer of the process holding the SOCKS endpoint is a direct leak (§12.2
item 9). `--egress-socks` is what makes that whitelist discoverable rather than typed;
`--watch-pid` pins the process when the SUT was started by something else.

The first run is [L-1 in `docs/measure/`](../measure/2026-12-05-baseline-live-egress.md): one egress,
10 s per level, 1/2/4/8 tunnels, over both the deployed reference bridge and `bench/refbridge.py`.
Both legs reproduced on a real path — aggregate falls as concurrency rises, and one chain leaked that
load into handshake latency (the §7 facade leak, time-to-`200` doubling at 8 tunnels) — and I1 held on
both, `direct_connections: 0` across 130 and 125 kernel samples. The tables are the record's; what
belongs to the design is what the run forced on the method:

- **Normalize to the peak level, never to 1 tunnel.** A live first level can end in under a second with
  a `200` and almost no body, and that level is then not a measurement of anything.
- **A body has three endings, and they mean different things.** The loader reports *cap* (everything it
  asked for arrived), *window* (the window ran out with the stream healthy — a legitimate steady-state
  rate) and *eof* (the stream was cut short inside the window — a transfer that never happened). Only
  *eof* fails the run; `--allow-partial` downgrades it to a reported number, and every level prints its
  delivered fraction with `SHORT(n)` or `win(n)`, so the two cannot be confused by a reader either.
  Accepting `200` as success was the mistake: a truncated body is indistinguishable from a fast level.
- **…and the divisor of a delivered fraction is itself a claim, so it needs a source.** `IMPLEMENTED`
  A delivered fraction divides by the target's own `Content-Length`, which the instrument now reads and
  records; when the target announces no length the fraction is printed as *asserted* and such a level cannot
  certify completion. A disagreement between `--target-bytes` and the declared size is a startup error naming
  both numbers, because the operator's typed constant is not evidence about the target. *window* split into
  *live* and *stalled* on a bound of `max(1 s, 20 % of the window)`, silence counting only against a declared
  size, and an errored tunnel now fails the run instead of being averaged into a rate — the old gate let a
  level whose single tunnel was reset mid-body exit zero. What it fixed and what it did not is pinned by
  `bench/test_measure.py`, which can be run against any copy of the instrument; measured against the version
  committed on 2026-12-05, six of its eight cases changed behaviour, and the byte counts it replaces were
  inflated by one response head per tunnel (84 B against the harness's own origin, ≈1.5 KiB against a live
  HTTPS target). The stall bound is still a chosen number, not a measured one: the instrument now records
  `max_gap_ms` per level precisely so the next live runs can set it from data.

- **The check earned its keep the hour it landed.** It found the truncation *in the reference itself*
  (§20 deviation 11: the pump sets its sockets non-blocking, then `sendall`s, so a full peer buffer ends
  the stream and closes both directions after `200` was sent). Chasing that attribution exposed two
  defects of this harness, both now fixed: the dummy egress did the same non-blocking `sendall` and lost
  the tail of every fast body, which is what had made an unthrottled run look "flat but healthy"; and the
  live I1 check counted every socket of the SUT as a leak when the tunnel was down, instead of reporting
  that it had nothing to judge. Neither error was visible while success meant a status line.

So a live record reports, per level: **delivered** (bytes moved ÷ bytes requested), aggregate as a
percent of the run's own peak, time-to-`200` as a multiple of a named level, and
`direct_connections` with its sample count. Absolute rates of the link stay out of the repository.

**M5's pass condition**, against that recorded curve, on the same command line with only `--sut-cmd`
changed: morok delivers 100 % of the body at least as high a tunnel count as the reference chain,
holds aggregate at or above its own peak through 16 tunnels, *and* keeps time-to-`200` flat. A chain
that reaches the same aggregate by making clients wait has failed §7, not passed §2.

One egress bounds every live record this project can produce today: nothing here can speak to
failover, stickiness across nodes, or §17 isolation, which need the second egress of §15.2.

What it reports per level: aggregate throughput, per-tunnel p50/p95, **time-to-`200` p50/p95**
(the facade metric of §7 — failover and load must not show up here), error counts, and
`direct_connections` — origin connections minus egress-relayed ones. A non-zero
`direct_connections` fails the run: the bridge went around an egress (I1). Because the egress and
origin are in-process and the target is a domain, the `ATYP=3` path is what is actually exercised.

Observed shape of the baseline, in unitless ratios so the record does not depend on the machine that
ran it: [C-1 in `docs/measure/`](../measure/2026-12-05-baseline-closed-loopback.md) — linear to 4
tunnels, sub-linear at 8, **regressing** at 16, with the median tunnel down to about a third of its
single-tunnel rate and time-to-`200` p95 ×4.5 between the 4- and 16-tunnel levels — reproduced three
times over, on the repaired harness. Same record, same instrument: failover over a dead node costs the
client nothing but handshake latency and no byte of the body (C-3t), and all nodes dead
answers `502` with no direct socket (C-4) — the two hardest readings of I1 and §6.2, proven
closed-world. That is the pathology §2 promises to remove, and it is what M5 is measured against.

Three caveats that must be checked before a verdict is believed:

1. **an unthrottled loopback run of the reference is not a flattering measurement, it is no
   measurement at all.** The reason found on 2026-12-05 is not the GIL but §20 deviation 11: with a fast
   producer, the reference's own pump hits a full client buffer, raises on the non-blocking `sendall`,
   and closes the stream — so the numbers describe how quickly connections died. The re-runs in the
   record (C-2 void, C-2b failing at 1, 2, 4 and 16 tunnels) are the evidence. The throttle settings are
   what keep a body intact long enough to be measured, which is the weaker-sounding but truer reason for
   the same rule: a verdict from an unthrottled run is not a verdict.
2. **the harness is a second process and can become the bottleneck.** If aggregate flattens while
   the SUT's CPU is idle, the harness is saturated, not the SUT; re-run with fewer origin threads
   or a second harness process.
3. **absolute go/no-go still needs a real egress** — that run is §21.1, not this closed loop. The
   harness proves correctness and relative behaviour under concurrency; it cannot speak for a WAN
   path, and its first-tunnel samples are unreliable there.

Results are recorded in [`docs/measure/`](../measure/) — one file per run set, with its question,
regime, command, ratios, caveats and verdict. That directory's README owns the format of a record and
the rule that a record carries ratios rather than rates.

---

*§22–§26 were added on 2026-12-05 after the design was compared against the proxy chain actually
deployed on a workstation — a filtering HTTP web proxy sitting in front of the same SOCKS egresses.
The comparison found three gaps that make the bridge a downgrade as a general-purpose proxy, and one
conclusion about scope that §2 must state honestly.*

## 22. Cleartext HTTP forwarding

A `CONNECT`-only front is not a general HTTP proxy. Clients that are configured with
`HTTP_PROXY` (not `HTTPS_PROXY`) send an absolute-form request —
`GET http://example.com/ HTTP/1.1` — and expect the proxy to perform the request and return the
response. Answering that `405` forces every such client onto a different path or onto `NO_PROXY`,
which is exactly the per-client, lossy mechanism §23 exists to replace.

`DECIDED` The front gains a second mode: **forward the cleartext request**. It is still not a
rewriting proxy — no filtering, no caching, no header synthesis, no TLS interception (I3 is
untouched; there is no TLS on this path to break).

What the mode normative detail looks like:

- the request line is rewritten from absolute-form to origin-form, `Host` is taken from the
  authority in the URL and the two are reconciled — a mismatch is `400`, not a guess;
- hop-by-hop headers are stripped before forwarding (`Proxy-Authorization`, `Proxy-Connection`,
  and the `Connection`-listed ones per RFC 7230 §6.1) and are never re-emitted on the response way
  out;
- methods: `GET HEAD POST PUT PATCH DELETE OPTIONS` are forwarded; `TRACE` is refused (`405`) and
  `CONNECT` is handled by §8 as before. A body streams through: it is never buffered, never parsed,
  and never re-sent — **I7 has no exceptions on this path**, so a `POST` is forwarded to exactly one
  upstream attempt, even when that attempt fails mid-body;
- the response is copied verbatim, including its status, framing and truncation. The bridge adds no
  `Via`, `Forwarded` or `X-Forwarded-*` header: inserting one would advertise the proxy inside the
  request and is a privacy change to the traffic (I4);
- a keep-alive upstream connection may be reused for one client's next request only when nothing
  about the previous exchange was ambiguous (`Connection: close`, a body of unknown length, or any
  parse fallback ends the connection instead).

The facade rule of §7 now covers both modes: the canonical status table gains the cleartext column,
and a destination's answer shape must not depend on which node carried it in either mode.

## 23. Destination bypass: which targets never leave through an egress

The deployed chain carries a forward table of roughly twenty rules whose meaning is one sentence:
*this destination class is reached directly, not through the tunnel* — the private ranges
(`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), link-local, the cloud metadata address, and
internal name suffixes (`.local`, `.lan`, `.internal`). A `CONNECT`-only bridge with `--allow-port`
cannot express this, and `NO_PROXY` cannot either: it is per-client, and its grammar is inconsistent
across runtimes (some understand CIDR, some only names and suffixes), so the same rule set has to be
re-derived in every client and silently diverges. A rule that must be duplicated across clients in
weaker dialects belongs in the shared component.

**What a match does was the owner's call, and it is made** (§15.10, 2026-12-05): the default action of a
bypass match is **`refuse`**. I1's wording in §3 is therefore untouched — *never go direct* — and the
direct route exists only where it was declared: a class that §23.2 pins to `direct` (`private`,
`loopback`), or one rule qualified `=direct`. It is never entered because an egress failed; every
failure, "all nodes dead" included, stays a loud `502`. The list then does two jobs with one grammar: by
default it is a **deny** list (`--bypass suffix:.internal` answers `403` without routing *or* resolving
the name), and it restores the deployed chain's behaviour with one deliberate declaration
(`--bypass private` — which is exactly the sentence the ~20-rule `forward` table means).

### 23.1 Matcher grammar

```
--bypass <class>                              # named classes, see 23.2
--bypass ip:<address>
--bypass cidr:<prefix length-notation>
--bypass domain:<exact-name>
--bypass suffix:<.starting-with-this>
--bypass <any-of-the-above>=direct|refuse     # the action for this one rule
--bypass-action direct|refuse                 # default action for an unqualified rule: refuse
--bypass-log <level>                          # counts only, never names (I4)
```

- evaluation is **first match wins**, in declaration order, before any node selection;
- `ip:`/`cidr:` match a **literal** IP from the client only;
- `domain:`/`suffix:` match a **name** only;
- a **named class carries the action pinned to it in §23.2**; `--bypass-action` sets the default only for
  an unqualified ad-hoc matcher, and only `=<action>` on the declaration itself flips a class. That is
  deliberate: `--bypass-action direct` must not be able to make the metadata address reachable as a
  side effect of flipping one other range;
- **the bridge never resolves a name to decide a bypass.** That single rule is what keeps this
  feature from becoming a DNS leak: matching `172.16.0.0/12` by resolving first would send the
  destination name to the local resolver on the path-selection step, which is I2 arriving through the
  back door. A name that is not name-matched goes to the egress even if it resolves to a private
  address — inside the tunnel that address belongs to the far side's network, which is the whole
  point of the egress.

This is why an internal service reached by IP (`172.16.x.x`) works and the same service reached by
name needs a `suffix:` rule: the two are different matches by design, and `--help` says so.

### 23.2 Named classes

| Class | Covers | Action when declared |
|---|---|---|
| `private` | `10/8`, `172.16/12`, `192.168/16`, `fc00::/7` | `direct` |
| `link-local` | `169.254.0.0/16`, `fe80::/10` | `refuse` |
| `metadata` | the cloud instance-metadata address, and the link-local it lives behind | `refuse` |
| `loopback` | `127.0.0.0/8`, `::1` | `direct` |

These four actions come from the class, not from `--bypass-action` (§23.1), so declaring a class is
itself the deliberate act: `private` and `loopback` are the only two that dial out, and both name
ranges that mean nothing on the far side of a tunnel.

`DECIDED` `metadata` refuses rather than going direct. A workstation proxy that will
happily forward a request to the instance-metadata endpoint is a credential-theft hop that needs
nothing but a cleartext `GET` — including the new §22 mode, which makes it reachable for the first
time for clients that only proxy `http://`. Reaching it deliberately is
`--bypass metadata=direct` — one rule, spelled out, where the alternative (§15.10's rejected default)
would have made it a property of every direct route at once. No ordinary workflow needs it, and the
person who does will type the flag.

### 23.3 Where the checks happen, in one order

`400` shape and method → **bypass match** → `--allow-port` → `503` limits → route (§17 front subset)
→ transport. The first step carries the first-octet test of §8: a stream that cannot be HTTP is answered
there, before a bypass is matched, a permit is taken or a socket is dialed. The order is normative: the
behavioural harness (§12.3) asserts it, because a client must
get `403` for a denied port and `502` for a dead egress reproducibly, and a
bypassed destination must not consume a connection permit.

Bypass hits are counted per class in the status document (`"bypass": {"private": 4, "metadata": 0}`)
— never per destination (I4).

## 24. Relationship to a proxy that already terminates HTTP

Honest scope, because a design that hides it is worth less than one that does not:

- building morok **removes nothing**. Other consumers dial the SOCKS endpoints directly; those
  endpoints stay. Adding a front to them adds a component rather than retiring one, and the design
  does not claim otherwise (§2 motivation is concurrency, facade and ownership — not
  "fewer processes");
- a filtering web proxy in the chain provides what morok deliberately will not: request blocking,
  header modification, content substitution. If the deployment uses any of that, morok is not a
  replacement for it and the two are complementary;
- therefore the useful composition is **morok above the existing chain** (§25): the web proxy keeps
  its filtering and its cleartext handling, morok becomes the thing that decides *which egress*
  carries a request, retries before `200`, and normalises what a client can observe. That is a
  capability neither component has alone, and it needs no cutover of the filtering rules.

## 25. Parent-proxy transport

`DECIDED` Add a second transport, `http-connect`: it dials the upstream proxy over TCP and issues
`CONNECT host:port HTTP/1.1` there, exactly as a client would. To the router it is an ordinary
`Transport`; to the front it is invisible (which is the §5.3 proof, used for real: the front
must not change).

```
--socks [<label>@]<host:port>                    # a SOCKS5 egress (unchanged)
--http-proxy [<label>@]<host:port>               # a parent HTTP proxy that only answers CONNECT
--http-proxy-auth <label>=<user:pass|env:VAR>    # optional, for that parent
```

Why it belongs here: the parent-proxy feature is how a workstation web proxy becomes one more
egress instead of a rival mechanism, and it is also the migration path — morok can be put in front
of the existing proxy on a new port, observed against it with
`bench/measure.py --proxy <existing>` versus `--proxy <morok>`, and only then repointed, client by
client through the fronts of §17.

Consequences kept honest: a `CONNECT`-only parent cannot serve the §22 cleartext mode, so a front
whose node set is a parent proxy answers cleartext requests with the canonical `502`-class reason
(`path-unsupported`), not with a fallback to another node; and cleartext through a parent that does
support it is forwarded in absolute form to that parent, which is a second proxy hop the operator has
then configured deliberately.

## 26. Cutover from a running proxy

`DECIDED` No milestone takes over an existing listener. Rules:

1. morok binds a **new** port; the current chain keeps its port until the owner moves clients;
2. parity is measured, not argued: same harness, same `--tunnels`, both proxies driven with
   `--proxy` in one session, plus the §12.3 behavioural suite against each;
3. clients move **per front** (§17) so a migration is one environment variable for one process
   class, and long-lived sessions are ended by their owner rather than by a restart of something
   under them;
4. the previous chain is left installed and startable — the rollback is repointing the variable,
   never reinstalling;
5. a destination that only worked because of a filter rule in the old proxy is found by the parity
   run before the move, not after: the checklist of §24 is the input to it.
6. a Python build reaches production only as an **installed copy** in the operator's own install
   directory, with its `sha256` recorded when it is placed there — the posture M6 takes for the binary.
   A service never runs the file inside a working checkout, because a checkout is exactly where the next
   untested edit lands; this repository names no install path, no port and no unit name (§1), so the
   prefix belongs to the operator's tooling, not here. Repointing a service and restarting it stay the
   owner's action.

## 27. Prototype-first route — `DECIDED` 2026-12-05

The specification is implemented in Python before it is implemented in Rust, and the Python build is the
oracle the Rust port is checked against. The reason is the shape of this project's risk: the hard part is
not Rust, it is the residue in a thousand-line behaviour contract — corners where §5–§13 and §22–§25 say
enough to review a patch by and not enough to write one from. A bridge of a few hundred lines of stdlib
Python makes each of those corners observable for the cost of an afternoon and leaves the port with
something stronger than a document to diff against. Deviation 11 (§20) is the argument in one example: it
was found by *running* two programs against each other, not by reading either.

### 27.1 The stages, all before M0

Their numbering is deliberately separate: the milestone table of §14 keeps its identifiers, because every
cross-reference in this document and in `docs/measure/` speaks them.

| # | Stage | Output | Gate |
|---|---|---|---|
| **P0** | Spec audit — walk §5–§13, §17, §18, §22, §23 and mark every point whose behaviour is not decidable from the text. | A gap list: one line each for what is missing and which §12.2 assertion would pin it. | An accepted gap is closed **in this document** before P1 code; none is improvised inside the prototype. |
| **P1** | The prototype in `pyproto/`: fronts (§17), selection and health (§6), resolution policy (§18), bypass (§23), cleartext (§22), canonical outcomes (§7). | An executable reading of the contract, with its own tests. Seeded 2026-12-06 by relocating the operator's deployed bridge (§27.2), so what remains is the contract's missing half, not a first draft. | `ruff` clean; every §12.2 item reproduced as an assertion; the no-direct-connection check green over a real tunnel. |
| **P2** | Staging deployment on the development host, on a staging port (§27.3), verified with `bench/measure.py` in live mode and with two nodes. | A record in `docs/measure/` in the shape of C-1 and L-2: question, regime, command, ratios, caveats, verdict. | Nothing reaches a production listener that has not passed P2 — and reaching it stays the owner's action (§26). |
| **P3** | The Rust port: M0…M8 as written, with parity added to each definition of done. | The shipped binary, plus a parity report. | §12.5 and the §2 verdict, unchanged. |

### 27.2 Two Python bridges, two roles

`DECIDED` 2026-12-06, amending the same section: **the deployed bridge is `pyproto/`**. It was relocated
here from the operator's tooling instead of being written beside it, so the program carrying real clients
and this repository's executable reading of the contract are one file with one line of development. The
argument is a measurement taken the day of the move: the copy in `bench/refbridge.py` differs from the
program it was ported from by 70 hunks, and every one of them is hygiene — English comments, mandatory
`--listen`/`--socks`, no destination-named log line. Two files that far apart mean every fix gets written
twice or one of them quietly rots.

| Artifact | What it is | May it get better | Compared on |
|---|---|---|---|
| `bench/refbridge.py` | the sanitized 1× baseline, frozen on purpose (AGENTS.md §7) | **no** — an improved baseline stops being a baseline | **throughput**, in the closed throttled regime (§21) |
| `pyproto/` | the specification made executable, and the program the operator installs | yes — it is the thing under development | **protocol behaviour only** (§27.4) |

What the move gives up is the third row of the original table — a production service this repository could
not touch — and that protection is restated where it now lives rather than dropped: production runs an
**installed copy**, never the checkout (§26 rule 6); the P2 gate still stands between a change and that
copy; and §27.3 keeps a development build from binding the production listener at all. `bench/refbridge.py`
keeps the defects it was frozen with — the stall §8 now forbids, deviation 8's `Proxy-Authenticate`,
deviation 11's truncating pump — because it is the yardstick, while `pyproto/` sheds them one named test at
a time. The move itself changed no protocol behaviour: with string literals normalised away, the two files
differ in the language of their messages, one named timeout constant, the removal of a destination from a
log line, and the startup validation that `--listen` must carry a host (I5).

### 27.3 Staging ports

§12.2 already requires tests to take ports from one configurable range, disjoint from any deployment
range. This route adds the deployment side of the same rule, because a development build and a production
bridge share this machine:

- the prototype is given its listen address **only** through the environment at its entry point, and no
  file in this repository names a production address (§1);
- it refuses to start when that address is already in use, naming the port and saying another process
  holds it — so pointing a development build at a live listener is a startup error, not an outage. With a
  supervisor restarting it, that error must be loud: a failing bind is reported once, with the port, and
  the unit's restart limits stay visible in the example file;
- the M6 example unit carries the same posture as everything else here: a placeholder address, with the
  real one appearing only in the operator's own unit.

### 27.4 Parity is behaviour, never rate

Parity means the observable surface: the status code for every §7.1 row, the framing of a cleartext
response (§22), which headers exist and which are stripped, which `CanonicalError` a transport condition
maps to, which node a destination selects under each strategy (§6), close semantics and the full byte
count of a body (the §12.2 item 15 rule), and the shape of the status document (§10).

Rates are excluded on purpose. The prototype's concurrency shape belongs to Python, not to morok, so
grading a Rust port against an interpreter's throughput would measure the language. Throughput keeps its
single home: §21, in the closed throttled regime, against the frozen baseline.

The instrument is §12.3's behavioural harness run against both binaries. The golden file is owned by this
document, not by either implementation: when the two disagree, one of them is wrong, and which one is
decided against the text here — never by majority, never by updating the golden file (§12.3).

### 27.5 What this route does not change

- morok ships as one Rust binary (§11). `pyproto/` is published as the record of how the design was
  validated, and it is also the program the operator installs (§26 rule 6) — the two roles do not merge:
  the installed thing is a copy, and the checkout stays a development tree. Nothing under `crates/`
  depends on it, as with `aitna/` (§3), and it is in no release artifact.
- §20 stays the deviation table of the **baseline**. A defect the prototype finds in itself is a failing
  test in `pyproto/`, not a row there.
- §21's method, both regimes and the delivered-fraction rule are untouched; P2 runs on them and records
  under the same contract (`docs/measure/README.md`).
- No invariant is relaxed for the prototype. I1–I8 bind it exactly as they bind the Rust build, and P1 is
  where a violation shows up cheaply instead of in review.
