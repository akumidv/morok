# morok

> **This file is the source of the user-facing description.** It is written first, in English, and
> [`README.md`](README.md) is its Russian translation: a change lands here, and the same change goes to
> the Russian file in the same edit — never the reverse, and never two documents that grow apart.
> `python3 scripts/check-readme-sync.py` fails on drift between them (section order and shape, options,
> status codes, links, table cells, the numbers in the measurement verdicts). Everything else in the
> repository is English for the same reason: `AGENTS.md` §10.

A local HTTP CONNECT proxy in front of one or more SOCKS5 egresses, built so that **what the client
can observe never depends on which egress is actually in use.**

> **Status: design phase.** The specification and development rules are here; there is no binary
> yet. Work is milestone-based (`docs/design/initial-design.md` §14) and the project is judged on two
> separate legs at M5: **throughput** — at least twice the reference bridge at 8–16 simultaneous
> tunnels — and **capability** — the invariants plus per-egress listeners, resolution through the
> egress, and tunnel supervision, which the reference does not do. Passing throughput is enough to
> ship; missing it is not enough to stop, because the capabilities are their own reason to exist. If
> both legs miss, the project closes and this README says why.

---

## What it does

```
app (only understands HTTP proxies)
        │  CONNECT host:443
        ▼
   morok  ── 127.0.0.1:<port>
        │
        ├──► egress A (SOCKS5) ──► remote network ──► host
        └──► egress B (SOCKS5) ──► remote network ──► host
```

Many tools can only be told about a proxy as `HTTP_PROXY=http://…`; some accept a `socks5://`
value there and then **silently ignore it and connect directly**, so the traffic leaves from the
wrong address and nothing reports it. Egresses, meanwhile, are usually handed out as SOCKS5
listeners. `morok` is the bridge between those two shapes: it speaks one client-facing protocol and
keeps any number of interchangeable paths behind it.

One egress per destination, chosen deterministically: the same destination address keeps using the
same egress while that egress is up. If an egress dies, the request is retried **within the same
client request, before the tunnel is established** — the client still just sees
`200 Connection established`. If nothing is reachable, you get an explicit `502` with the reason per
egress, because a proxy that quietly sends traffic out directly is worse than one that is down.

The name is Russian *морок* — an illusion cast over something so its true nature stays hidden. The
facade is one thing; what is behind it is another, and the difference is not observable from
outside.

## Guarantees

1. **Never direct.** No reachable egress ⇒ `502` with per-egress reasons. There is no code path that
   opens a connection without going through the router. A destination that matches the bypass list is
   **refused**, not dialed; a stream leaves the tunnel only for a class or rule you explicitly marked
   `direct` (§"Which destinations skip the tunnel"). A failed egress is never a reason to go direct.
2. **Names are resolved by the far side.** Domains are forwarded as domains; `morok` never resolves
   a target you give it, so nothing about your destinations leaks to local DNS.
3. **Nothing is terminated.** After the handshake it is a byte pump: no TLS interception, no HTTP
   rewriting, no inspection.
4. **Nothing useful is logged.** No destination names, headers, or payloads in logs, metrics, or the
   status endpoint — only the daemon's own errors.
5. **It listens where you said.** The host part of a listen address is mandatory; an unrecognised
   flag, field, or value makes the daemon exit non-zero instead of picking a default.
6. **No SSH implementation inside the binary.** Cryptography, host keys and key material stay in
   the system SSH client, which is audited and which you configure; `morok` only supervises that
   process if you ask it to (§design §19). There is no option that weakens host-key checking.
7. **Bounded.** Connection count, buffers, header size, DNS cache, restarts and retries all have
   limits; over the connection limit you get `503` + `Retry-After`, never an unbounded spawn.
8. **A response is never cut short.** A slow reader applies backpressure to the producer; it does not
   end the stream. This is not a theoretical concern: the reference bridge sets its sockets
   non-blocking and then calls `sendall`, so a full client buffer raises, is caught, and closes both
   directions — after `200` has already been sent. Measured with the harness in
   `docs/measure/`, recorded as `docs/design/initial-design.md` §20 deviation 11, and pinned by a test
   (§design §12.2 item 15).

## What it is not

- Not an anonymity tool and not traffic obfuscation — it hides *which path* is used, not *that* a
  proxy is used.
- Not a bandwidth upgrade. Throughput is set by the network path behind the egress; more tunnels in
  parallel buy availability, not speed.
- Not a VPN, not a firewall, not a TLS termination point, not an SSH client. It *does* start and
  watch the tunnel processes you configure — the protocol stays outside the binary, the lifecycle
  does not.
- No per-destination **egress selection**. "This destination through that egress" is expressed by which
  port you point the client at, not by a rule language (§design §17). The one destination-based list
  the daemon does keep is the bypass list (§design §23), which decides *whether to proxy at all* —
  never which exit carries a proxied request.
- Not a content filter. Blocking, header rewriting and response substitution belong to a web proxy;
  `morok` can sit in front of one and route around it, but it will not become one (§design §24).

## Requirements

- Linux, x86-64 baseline build (no AVX2 requirement — it runs on older server hardware).
- A SOCKS5 listener reachable from the machine, produced by whatever tunnels your egress (an SSH
  dynamic forward, a local client, anything else).
- Nothing else at runtime: the binary is statically linked.

## Usage

```bash
# one egress
morok --listen 127.0.0.1:8080 --socks 127.0.0.1:1080

# several egresses, stable per destination (default), with health and background probing
morok \
  --listen 127.0.0.1:8080 \
  --socks 127.0.0.1:1080 --socks 127.0.0.1:1081 \
  --strategy hash --max-fails 3 --fail-timeout 30 \
  --probe 1.1.1.1:53 --probe-interval 15 \
  --max-conns 512 --idle-timeout 3600

# then point the client at it
export HTTPS_PROXY=http://127.0.0.1:8080
curl -x http://127.0.0.1:8080 -sS https://example.com/ -o /dev/null -w '%{http_code}\n'
```

All values can also come from the environment (one key per flag) for service installation. There is
no configuration file on purpose: file schemas get guessed, and a guessed default is how a proxy
ends up listening on the wrong interface.

### Choosing which egress a client uses

The shared listener gives you resilience: it holds every egress, retries inside the request, and
hides which one carried the bytes. When you need the opposite — this workload out of that specific
exit — you ask for a dedicated listener instead of a routing rule:

```bash
morok \
  --front shared@127.0.0.1:8080 \
  --front lab@127.0.0.1:8081 --front-nodes lab=node-b \
  --front lab-heavy@127.0.0.1:8082 --front-nodes lab-heavy=node-a+node-c \
  --socks node-a@127.0.0.1:1080 --socks node-b@127.0.0.1:1081 --socks node-c@127.0.0.1:1082
```

| Front | Behaviour |
|---|---|
| `shared` | every egress, `--strategy` applies, failover across all of them — this is the "give me stability" port |
| `lab` | only `node-b`; if that egress is down the request fails `502` rather than silently leaving through another one |
| `lab-heavy` | fails over inside `node-a`/`node-c` only, and can be capped (`--front-max-conns`) so it cannot starve `shared` |

Every front is the same code path with a smaller candidate set, so the status endpoint, error
shapes and timing rules are identical. Only one front serves `/_bridge/status` (`--admin-front`);
the others answer `405` there, so a pinned port cannot be used to enumerate your fleet. Unknown
front names, unknown node labels and unrecognised override keys are startup errors, not defaults.

### Letting morok run the tunnels

`--socks` consumes a SOCKS5 socket that already exists. If you would rather the daemon own the
whole path, declare the tunnel instead — morok starts, watches and restarts the system `ssh`:

```bash
morok --listen 127.0.0.1:8080 \
      --tunnel node-a=ssh:<ssh-config-host-alias> \
      --tunnel node-b=ssh:<another-alias>;port=1082
```

The child command line is a fixed template (`ssh -N -o ControlMaster=auto -o ControlPath=…
-o ExitOnForwardFailure=yes -o BatchMode=yes -D <socket-or-port> <alias>`) and **nothing in
`morok`'s configuration can add an option to it** — host-key policy, identity files and user names
live in your `ssh_config`, where they belong, and there is no flag that disables key checking.
Each node reports two independent facts: whether the process is up (`tunnel`) and whether bytes
actually flow (`state`). Tunnels you started yourself are never touched: `--socks` endpoints are
probed, not managed.

### Name resolution

By default nothing is resolved locally: a domain is handed to the egress as a domain (`ATYP=3`) and
the far side resolves it. If a particular exit has a bad resolver, `--dns via-egress <ip:port>`
makes the bridge ask for the address **through the same egress that will carry the connection** and
cache the answer. There is no mode that resolves on this machine, and no fallback to local when a
query fails — a failed query is an error, not a downgrade.

### Plain HTTP, not only CONNECT

`CONNECT` carries TLS, which is most of what modern clients do — but a client configured with
`HTTP_PROXY` (rather than `HTTPS_PROXY`) does not tunnel at all: it sends the whole request to the
proxy and expects a response. A bridge that answers `405` there is not a proxy for that client, it is
an obstacle, and the usual workaround (`NO_PROXY` for `http://`) means the traffic leaves the machine
untunnelled. So cleartext requests are forwarded too — in v1, at M3, not as a later addition
(§design §15.11), because a tool that answers `405` to `HTTP_PROXY` can only ever stand *in front of*
the proxy you already run.

Forwarded means forwarded: the URL is rewritten to origin-form, the hop-by-hop `Proxy-*` headers are
removed, the response comes back byte for byte. `morok` does not filter, block, rewrite, cache or
inject anything, and it adds no `Via` or `X-Forwarded-*` header — that would advertise the proxy
inside your request. A `POST` is written to exactly one upstream attempt: retry-after-failure does not
exist past the handshake (§design §7, I7), so a body is never duplicated.

One consequence is worth naming, because it is the opposite of the rest of this tool: cleartext makes
the **instance-metadata address** reachable by an ordinary `GET` from anything that can reach the
proxy. That is why it is refused by default (§design §23.2) rather than sent directly.

### Which destinations skip the tunnel

A workstation's proxy table has one job besides choosing an exit: *this address is not proxied at all*.
`NO_PROXY` can express that only per client, and inconsistently — some runtimes understand CIDR, others
only name suffixes — so the same rule has to be re-typed everywhere and quietly diverges. `morok` keeps
one list and applies it identically to every client:

```bash
morok --listen 127.0.0.1:8080 --socks node-a@127.0.0.1:1080 \
      --bypass private --bypass suffix:.internal --bypass cidr:172.16.0.0/12=direct
```

Three different outcomes on one line, and which one you get is spelled out per rule: `private` is a
class whose action is fixed (`direct`), `suffix:.internal` is an ad-hoc rule and by default *refuses*,
`cidr:172.16.0.0/12=direct` goes direct because it says so.

First match wins, evaluated before any egress is chosen and before the connection limit is charged.
`cidr:` and `ip:` match a **literal** address the client asked for; `domain:` and `suffix:` match a
**name**. The asymmetry is deliberate and load-bearing: `morok` never resolves a name to decide a
bypass, because matching a private range by resolving first would leak the destination to the local
resolver — invariant I2 arriving through the back door. Practically: an admin box reached by IP matches
its range, the same box reached by hostname needs a `suffix:` rule.

Built-in classes carry their own action, and that is the whole of the direct path: `private`
(`10/8`, `172.16/12`, `192.168/16`, `fc00::/7`) and `loopback` go direct; `link-local` and `metadata`
are refused.

**Anything you write yourself defaults to refusal (§design §15.10).** An unqualified rule answers `403`
and opens no socket, so the list does double duty as a deny list, and the first guarantee above stays
absolute rather than softened to "never *silently* direct": the only way a stream leaves without an
egress is a declaration that says so. Widen it deliberately with `=<direct>` on one rule, or
`--bypass-action direct` for every unqualified rule at once; a class flips only per rule, so making one
internal range reachable directly cannot accidentally make the instance-metadata address reachable too.
The cost of the default is stated in `--help` rather than hidden: a destination that should have gone
direct now fails with `403` until you declare it — a gap in your configuration, not a network fault, and
the status endpoint counts the class that matched so you can see which one.

### Sitting in front of a proxy you already run

`morok` is not a replacement for a filtering web proxy — blocking, header rewriting and content
substitution are things it deliberately will not do (§design §24). The useful composition is the other
way round: point `morok` at the existing proxy as if it were another exit, and let `morok` be the part
that decides *which* egress carries the request, retries before the handshake completes, and keeps the
behaviour uniform.

```bash
morok --front shared@127.0.0.1:8080 --front-nodes shared=filter,lab \
      --http-proxy filter@127.0.0.1:<web-proxy-port> \
      --socks lab@127.0.0.1:1080
```

The parent proxy is an ordinary transport, so the front code does not change and both appear in the
status output as nodes. One limit follows from the parent's protocol: a `CONNECT`-only parent cannot
serve cleartext requests, and a front whose nodes are all such parents answers the canonical
`502`-class reason instead of quietly rerouting to another egress.

This is scheduled work rather than a sketch: `--http-proxy` is milestone M8, kept in scope on
2026-12-05 (§design §15.12), and the price named there is a second transport that has to pass the same
behavioural harness as SOCKS5, so a parent and a tunnel are indistinguishable to the client or the
difference is a defect.

Nothing here removes a component: consumers that dial the SOCKS endpoints directly keep doing so, and
`morok` is an addition, not a subtraction. The claim in §"What it does" is uniformity, resilience and
ownership — not fewer processes.

### Options

| Flag | Default | Meaning |
|---|---|---|
| `--listen <host:port>` | — | Bind address. Host part is **required**; `:8080` is an error. |
| `--socks [<label>@]<host:port>` | — | An egress. Repeatable, and accepts comma-separated lists. At least one is required. `label` is the opaque name used in status output and logs; omitted ⇒ `node-<n>`. |
| `--strategy hash\|fifo\|round` | `hash` | Egress choice order. `fifo` = config order as priority. `round` rotates the source address per request — wrong wherever identity stability matters. |
| `--max-fails <n>` | `1` | Consecutive failures before an egress is set aside. |
| `--fail-timeout <sec>` | `60` | How long it stays set aside. A set-aside egress is still tried when all of them are set aside. |
| `--probe <host:port>`, `--probe-interval <sec>` | off | Background liveness check so a dead egress is discovered before your first request pays for it. |
| `--connect-deadline <sec>` | `10` | **Shared** budget for all attempts of one request — failover is not allowed to be visible as latency. |
| `--max-conns <n>` | `512` | Concurrent tunnels; over the limit ⇒ `503` + `Retry-After`. |
| `--idle-timeout <sec>` | `3600` | Tunnel idle timeout; `0` = never (long-lived client sessions). |
| `--allow-port <port>` | all | Repeatable allow-list; once used, anything else gets `403`. |
| `--status-path <path>` | `/_bridge/status` | Local JSON status endpoint. |
| `--log <level>` | `warn` | Daemon's own messages. Client traffic is never logged, at any level. |
| `--front <name>@<host:port>` | — | A named listener. Repeatable; `--listen` is shorthand for one shared front. |
| `--front-nodes <name>=<a>[+<b>…]` | all egresses | Restricts a front to those egresses. It never spills into the others. |
| `--front-strategy\|--front-allow-port\|--front-idle-timeout\|--front-max-conns <name>=<value>` | inherits | Per-front overrides of the global option of the same name. |
| `--admin-front <name>` | first declared | The only front that answers the status endpoint. |
| `--dns via-egress <resolver-ip:port>` | off | Resolve through the egress that will carry the stream. The resolver address is one that works **on the far side**. |
| `--dns-cache-size <n>` | `4096` | Bound on the resolution cache. |
| `--bypass <class\|ip:…\|cidr:…\|domain:…\|suffix:…>[=<action>]` | none | Destinations that are not carried by an egress. First match wins, before routing and before the connection permit. `private`/`loopback` go direct, `link-local`/`metadata` refuse; `=direct` or `=refuse` overrides one rule. |
| `--bypass-action direct\|refuse` | **`refuse`** | The action for an **unqualified ad-hoc rule** — a class keeps its own. Refusal is `403` with no socket and no resolution (§design §15.10). |
| `--http-proxy [<label>@]<host:port>` | — | A parent HTTP proxy used as another egress (it answers `CONNECT`). Repeatable, like `--socks`. Milestone M8. |
| `--http-proxy-auth <label>=<user:pass\|env:VAR>` | off | Credentials morok presents **to** a named parent proxy. Nothing here authenticates morok's own clients — it does not (§design §15.3). |
| `--tunnel <label>=ssh:<alias>[;socket=<path>\|;port=<n>]` | — | Let the daemon own this egress's tunnel. Endpoint is a unix socket unless you ask for a port. |
| `--tunnel-start lazy\|eager` | `lazy` | Start a tunnel on first use, or at boot. |
| `--tunnel-max-restarts <n>` | `10`/window | After that the node is parked as unrecoverable and reported — never quietly skipped. |
| `--shutdown-grace <sec>` | `10` | How long live tunnels get to drain before their sockets are closed and children terminated. |

### Status

```bash
curl -s http://127.0.0.1:8080/_bridge/status
```

Returns version, uptime, active/peak tunnels, and per-egress state (`alive`/`probing`/`dead`,
success and failure counters, consecutive failures, when a set-aside expires, connect latency p95,
last failure class). Node addresses are not in the payload — the label maps to them in your own
configuration. Supervised nodes report the process separately from the path (`tunnel`:
`starting`/`up`/`restarting`/`unrecoverable`, restart count), so "the ssh child is alive" is never
confused with "bytes get through". Only the admin front answers this path.

### Responses you can expect

| Status | Meaning |
|---|---|
| `200` | Tunnel established — this is the only success shape, for every egress and every strategy. |
| `400` | Malformed request line. |
| `431` | Request header block over 64 KiB. |
| `403` | Target port is outside the enabled allow-list, or a bypass rule refused the destination — which is what an unqualified `--bypass` does by default. |
| `405` | A method that is neither `CONNECT` nor a forwardable cleartext request; and the status path on a front that is not the admin front. |
| `502` | No egress reachable; the body names each egress label and a reason class. |
| `503` | Connection limit reached; `Retry-After` is set. |

## Building

The design is built twice: first in Python, then in Rust. `pyproto/` is that first build — a development
instrument, not a product and not a benchmark: it exists to prove the specification is complete enough to
implement and to serve as the behaviour oracle the Rust port is checked against (design §27). It runs on
staging ports only, and it is never measured on throughput — a rate comparison between an interpreter and
a compiled bridge would grade the language. morok itself ships as one Rust binary, described below.

Builds happen in a pinned container or in CI, never on a production host. The build script and the
checksum manifest are delivered in milestone M6; the intended interface is:

```bash
./scripts/build.sh   # M6 → dist/morok-<version>-x86_64-unknown-linux-musl.tar.gz + SHA256SUMS
```

The release binary is `x86_64-unknown-linux-musl`, baseline x86-64, statically linked, and built
with a fixed toolchain so the recorded `sha256` is reproducible. Built binaries are never committed;
the checksum file is.

## Running as a service

The example unit file ships in M6. The shape that matters, so you can judge it before it exists:

- run as a dedicated unprivileged user, binary in a root-owned directory that user can read and
  execute;
- `ExecStartPost` checks that the loopback port really is the listening socket — a second net
  against the one failure mode that would matter (an unintended bind on a host with no packet
  filter);
- keep the previous bridge installed as the rollback: switching is one `systemctl stop` / `start`,
  never a deletion.

## Troubleshooting

| Symptom | Cause | Do |
|---|---|---|
| `502 … refused` for every egress | The SOCKS listeners are down (tunnel process not running or died). | Check `/_bridge/status` first — it tells you which egress failed and when it was last seen alive. `502` is morok working as designed: it refuses to send your traffic out directly. |
| `200` but the request fails later | The target or the far-side DNS is the problem, not the bridge. | `--log debug` shows the egress label and failure class only; no destination names are available by design. |
| First request slow, later ones fast | An egress was set aside and is being re-probed. | Shorten `--fail-timeout` or enable `--probe`. |
| `503` | `--max-conns` reached. | Raise it, or check for clients holding idle tunnels open (`active` in status). |
| Client appears to bypass the proxy | The client ignores proxy variables it does not implement. | Confirm with the `curl -x` check above; morok listens only where you told it to. |
| Will not start | Unknown flag, bare listen address, no `--socks`. | The error names the offending option. There are no implicit defaults for these — that is I5. |

## Repository map

| Path | Contents |
|---|---|
| [`README.md`](README.md) | The Russian translation of this file: the description as a Russian reader meets it, derived from this one and checked against it by `scripts/check-readme-sync.py`. |
| `README.en.md` | This file — the source both are written from, in English. |
| [`AGENTS.md`](AGENTS.md) | Development rules: invariants, layering, Rust, testing, hygiene. Read before contributing. |
| [`docs/design/initial-design.md`](docs/design/initial-design.md) | The specification: problem, invariants, architecture, node model, normalizer, protocol constraints, CLI, observability, delivery, test plan, milestones, open questions. |
| [`docs/measure/`](docs/measure/README.md) | Recorded measurement runs: the baseline's degradation curve on closed loopback and the real-egress reference curve the go/no-go is scored against. Ratios, commands and verdicts — absolute link numbers stay out of the tree. |
| `aitna/akmon` | Git submodule: agent/development tooling. Not a code dependency — nothing in the Rust tree may read it. |
| `crates/` | Rust workspace: `morok` (binary), `morok-core`, `morok-transport-socks5`, `morok-transport-dummy`, `morok-tunnel-ssh`. Created at M0. |
| [`bench/`](bench/README.md) | The measurement instrument and the 1x baseline it compares against: `bench/measure.py`, `bench/refbridge.py`. Standard-library Python, runs offline. |
| `pyproto/` | The Python prototype of the design: the specification made executable, used to find gaps in it and as the behavioural oracle the Rust port is checked against (design §27). A development instrument — never shipped, never compared on throughput. Created at P1. |
| `scripts/` | Development-side helpers, each installing nothing and leaving nothing behind: `staging-tunnel.sh` raises and drops a second SOCKS endpoint so multi-node behaviour can be measured over a real tunnel, and refuses to share a port with a listener it does not own; `staging-socks-direct.py` wraps this machine's own route in a SOCKS5 endpoint, which is how a second *network* is measured on a host whose tunnels all exit at one address; `check-readme-sync.py` fails when `README.md` stops being a translation of this file. |
| `aitna/` | Dev-layer root for the attached agent tooling: the `akmon` submodule plus its integration record (`aitna/.akmon.toml`), backlog and memory. Never a code dependency. |
| `QWEN.md`, `CLAUDE.md`, `GEMINI.md`, `.github/copilot-instructions.md`, `.claude/`, `.codex/`, `.agents/` | Generated thin pointers into `aitna/akmon`, written by `akmon sync`. They are output, not source: edit `AGENTS.md` or akmon and re-run `python3 aitna/akmon/bin/sync.py`. |

## Reporting problems

For a security issue, do not open a public issue: include the version, the exact flags, the status
endpoint output, and the daemon's own log lines. Destination names and payloads are never required
to reproduce a defect — if you find yourself pasting them, that itself is a bug worth reporting,
because this tool is designed not to have them.

## License

MIT — see [`LICENSE`](LICENSE). Chosen 2026-12-05 (§design §15.5); the workspace metadata declares the
same when M0 creates it. The copyright line reads `the morok authors` rather than a name, and whoever
holds the project is expected to replace it deliberately.
