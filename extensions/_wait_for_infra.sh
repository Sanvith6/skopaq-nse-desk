#!/usr/bin/env bash
# Shared infra readiness guard for systemd --user scheduled jobs.
# Polls Docker Postgres (5433) and Redis (6380) up to 60s on wake/boot
# so Persistent=true timers never fail with Connection refused.

wait_for_infra() {
  local max_wait="${1:-60}"
  local interval=2
  local elapsed=0
  local pg_host="${PG_HOST:-127.0.0.1}"
  local pg_port="${PG_PORT:-5433}"
  local redis_host="${REDIS_HOST:-127.0.0.1}"
  local redis_port="${REDIS_PORT:-6380}"
  local py_bin="${PYTHON_BIN:-python3}"

  while (( elapsed < max_wait )); do
    if "${py_bin}" - "$pg_host" "$pg_port" "$redis_host" "$redis_port" <<'PYEOF'
import socket, sys
ph, pp, rh, rp = sys.argv[1], int(sys.argv[2]), sys.argv[3], int(sys.argv[4])
for h, p in ((ph, pp), (rh, rp)):
    with socket.create_connection((h, p), timeout=1.5):
        pass
PYEOF
    then
      if (( elapsed > 0 )); then
        echo "[INFO] Infra ready after ${elapsed}s wait (${pg_host}:${pg_port}, ${redis_host}:${redis_port})."
      fi
      return 0
    fi
    echo "[WAIT] Infra not ready yet (${elapsed}s/${max_wait}s) — retrying in ${interval}s..."
    sleep "${interval}"
    elapsed=$(( elapsed + interval ))
  done

  echo "[ERROR] Timed out waiting ${max_wait}s for Postgres (${pg_host}:${pg_port}) / Redis (${redis_host}:${redis_port})." >&2
  return 1
}
