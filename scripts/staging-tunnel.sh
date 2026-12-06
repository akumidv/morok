#!/usr/bin/env bash
# Start or stop a second SOCKS5 endpoint for measurement, installing nothing.
#
# Why this exists: the live leg of §21 wants more than one node, so that selection across endpoints,
# dead-node marking, pre-200 retry and the §17 isolation rule can be exercised over a real tunnel
# instead of only over the harness's dummy egresses. A second tunnel to the same egress host gives two
# nodes on ONE path: it does not measure path independence, which is what §15.4 asks. Say which of the
# two you believe you are measuring.
#
# Nothing here is persistent: no systemd unit, no edit to ~/.ssh/config, no autostart. The forward lives
# as long as the process this script starts, and `stop` ends it.

set -euo pipefail

: "${MOROK_SSH_ALIAS:?name the ssh host that carries the first tunnel}"
: "${MOROK_STAGE_SOCKS_PORT:?name the loopback port for the staging endpoint}"

fixture_dir="${XDG_CACHE_HOME:-$HOME/.cache}/morok-bench"
fixture_config="${fixture_dir}/fixture-ssh-config"
pid_file="${fixture_dir}/fixture-${MOROK_STAGE_SOCKS_PORT}.pid"
stage_alias="morok-stage"
endpoint="127.0.0.1:${MOROK_STAGE_SOCKS_PORT}"

port_listening() {
  ss -ltn 2>/dev/null | awk -v want="${endpoint}" '$4 == want { found = 1 } END { exit !found }'
}

stop_fixture() {
  if [[ -f "${pid_file}" ]]; then
    local pid
    pid="$(cat "${pid_file}")"
    if kill -0 "${pid}" 2>/dev/null; then
      kill "${pid}"
      echo "stopped fixture pid ${pid}"
    else
      echo "fixture pid ${pid} was already gone"
    fi
    rm -f "${pid_file}"
  else
    echo "no fixture pid file at ${pid_file}; nothing stopped"
  fi
  if port_listening; then
    echo "warning: ${endpoint} is still listening, and not on a pid this script owns" >&2
    exit 1
  fi
}

start_fixture() {
  # Never share a port. A measurement driven through a socket someone else holds is not this run's
  # measurement, so a collision is an error rather than something to retry around.
  if port_listening; then
    echo "error: ${endpoint} is already listening; pick another MOROK_STAGE_SOCKS_PORT" >&2
    exit 1
  fi

  install -d -m 700 "${fixture_dir}"
  # Copy the operator's config and add one alias that carries the staging forward and nothing else. The
  # real ~/.ssh/config is never written: a Host pattern matches its alias literally, so the first
  # tunnel's DynamicForward does not follow into the fixture and the two endpoints stay separate.
  python3 - "${fixture_config}" "${MOROK_SSH_ALIAS}" "${stage_alias}" "${MOROK_STAGE_SOCKS_PORT}" <<'PY'
import pathlib, re, sys

dst, source_alias, staged_alias, staged_port = sys.argv[1:5]
text = (pathlib.Path.home() / ".ssh/config").read_text()
blocks = [b for b in re.split(r"(?m)^(?=Host\s)", text) if b.strip()]
try:
    base = next(b for b in blocks
                if re.fullmatch(rf"(?i){re.escape(source_alias)}",
                                (b.splitlines()[0].split(None, 1)[1] if len(b.splitlines()[0].split()) > 1 else "")))
except StopIteration:
    raise SystemExit(f"error: no Host {source_alias} block in ~/.ssh/config") from None

# Drop the block's own forwards so the fixture binds only the staging port; keep identity, ciphers and
# keepalives, because host-key policy stays OpenSSH's and the measurement should ride the same session
# shape as the tunnel under test.
body = re.sub(r"(?im)^\s*(Dynamic|Local|Remote)Forward\s+.*$", "", base).rstrip("\n")
block = body.replace("Host ", f"Host {staged_alias} ", 1) + f"\n    DynamicForward 127.0.0.1:{staged_port}\n"
pathlib.Path(dst).write_text(text.rstrip("\n") + "\n\n# staging fixture, written by scripts/staging-tunnel.sh\n" + block)
pathlib.Path(dst).chmod(0o600)
PY

  # Not `-o ClearAllForwardings=yes`: that option also clears forwards given on the command line and in
  # the alias, which yields an ssh session that is connected, healthy, and forwarding nothing.
  nohup ssh -F "${fixture_config}" -N -o BatchMode=yes -o ExitOnForwardFailure=yes \
    -o ServerAliveInterval=10 -o LogLevel=ERROR "${stage_alias}" >/dev/null 2>&1 &
  echo $! >"${pid_file}"

  for _ in 1 2 3 4 5 6 7 8 9 10; do
    port_listening && break
    sleep 1
  done
  if ! port_listening; then
    echo "error: fixture did not bind ${endpoint}; see the pid in ${pid_file}" >&2
    exit 1
  fi
  echo "fixture listening on ${endpoint} (pid $(cat "${pid_file}"))"
  cat <<VERIFY
verify it by connecting through the endpoint, never by the pid being alive:
  curl --socks5-hostname ${endpoint} -s https://api.ipify.org
Do not add --noproxy to that check: --noproxy overrides --socks5-hostname and the same command then
succeeds over a direct connection while the endpoint is dead. Compare the answer with the first
tunnel's: an identical address means one path, and only node mechanics are being measured.
VERIFY
}

case "${1:-start}" in
  start) start_fixture ;;
  stop)  stop_fixture ;;
  status)
    if port_listening; then echo "${endpoint} listening"; else echo "${endpoint} not listening"; fi
    [[ -f "${pid_file}" ]] && echo "pid file: $(cat "${pid_file}")" || true
    ;;
  *)
    echo "usage: MOROK_SSH_ALIAS=<host> MOROK_STAGE_SOCKS_PORT=<port> $0 [start|stop|status]" >&2
    exit 2
    ;;
esac
