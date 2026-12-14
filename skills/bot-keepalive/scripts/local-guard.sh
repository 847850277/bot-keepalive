#!/bin/bash
# Zero-token local background self-healing loop for Grok Bot cloud computer (Plan A).
#
# Runs check-and-heal.sh --local-only every GUARD_INTERVAL_SECS (default: 60s) to handle:
#   - Layer 1a: wrapper/service crash -> restarts via START_SCRIPT
#   - Layer 1b: frpc crash (when FRPC_MATCH_PATTERN is set) -> restarts via FRPC_START_SCRIPT
#   - Layer 2:  wedged tunnel (e.g. agy remote-control serve stuck on :443) -> kills ONLY leaf PID
#
# Consumes 0 Grok Bot tokens. Never touches ~/.keepalive/watcher.lock or calls WakeParent.
# Pair with external scripts/frps-webhook-watchdog.sh for VM freeze / reboot recovery.
#
# Usage:
#   # Start detached (idempotent; flock guarantees at most one instance):
#   JOB_NAME=agy START_SCRIPT=/path/to/start.sh \
#   MATCH_PATTERN="agy-wrapper" FRPC_MATCH_PATTERN="frpc -c" \
#   LEAF_CMDLINE_EXACT="agy|remote-control|serve|" \
#   CLI_LOG_LINK="$HOME/.gemini/antigravity-cli/cli.log" \
#   setsid nohup /path/to/local-guard.sh >/dev/null 2>&1 < /dev/null &
#
#   # Run a single check (useful for testing):
#   ... local-guard.sh --once
#
# Env vars (all check-and-heal.sh env vars are forwarded, plus):
#   GUARD_INTERVAL_SECS     Seconds between local checks (default: 60)
#   GUARD_LOCK_FILE         flock path for single-instance lock (default: ~/.keepalive/local-guard.lock)
#   GUARD_LOG_FILE          Log file path (default: ~/.keepalive/local-guard.log)
#   GUARD_MAX_LOG_BYTES     Rotate log when exceeding this many bytes (default: 5242880 = 5 MiB)
#   GUARD_LOG_ALL           Set to 1 to log healthy ticks too (default: 0, logs state changes/heals only)
#   CHECK_AND_HEAL_SCRIPT   Path to check-and-heal.sh (default: sibling script in same directory)
set -euo pipefail

RUN_ONCE=0
for arg in "$@"; do
  case "$arg" in
    --once) RUN_ONCE=1 ;;
    -h|--help)
      sed -n '2,29p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "Unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CHECK_AND_HEAL_SCRIPT="${CHECK_AND_HEAL_SCRIPT:-${SCRIPT_DIR}/check-and-heal.sh}"
GUARD_INTERVAL_SECS="${GUARD_INTERVAL_SECS:-60}"
KEEPALIVE_DIR="${HOME}/.keepalive"
GUARD_LOCK_FILE="${GUARD_LOCK_FILE:-${KEEPALIVE_DIR}/local-guard.lock}"
GUARD_LOG_FILE="${GUARD_LOG_FILE:-${KEEPALIVE_DIR}/local-guard.log}"
GUARD_MAX_LOG_BYTES="${GUARD_MAX_LOG_BYTES:-5242880}"
GUARD_LOG_ALL="${GUARD_LOG_ALL:-0}"

if [ ! -x "$CHECK_AND_HEAL_SCRIPT" ] && [ ! -r "$CHECK_AND_HEAL_SCRIPT" ]; then
  echo "check-and-heal.sh not found at: $CHECK_AND_HEAL_SCRIPT" >&2
  exit 1
fi

mkdir -p "$(dirname "$GUARD_LOCK_FILE")" "$(dirname "$GUARD_LOG_FILE")"

rotate_log_if_needed() {
  if [ -f "$GUARD_LOG_FILE" ]; then
    local size
    size=$(stat -c %s "$GUARD_LOG_FILE" 2>/dev/null || echo 0)
    if [ "$size" -gt "$GUARD_MAX_LOG_BYTES" ]; then
      mv -f "$GUARD_LOG_FILE" "${GUARD_LOG_FILE}.1"
    fi
  fi
}

log_line() {
  rotate_log_if_needed
  printf '%s [pid=%s] %s\n' "$(date -Is 2>/dev/null || date)" "$$" "$1" >> "$GUARD_LOG_FILE"
}

run_check() {
  local out rc=0
  out=$(bash "$CHECK_AND_HEAL_SCRIPT" --local-only 2>&1) || rc=$?
  # Log if unhealthy, self-healed, non-zero exit, or verbose logging requested
  if [ "$rc" -ne 0 ] || [ "$GUARD_LOG_ALL" = "1" ] \
     || ! printf '%s' "$out" | grep -q '"job":"ok"' \
     || ! printf '%s' "$out" | grep -q '"tunnel":"ok"' \
     || ( printf '%s' "$out" | grep -q '"frpc":"' && ! printf '%s' "$out" | grep -qE '"frpc":"(ok|skipped)"' ); then
    log_line "rc=${rc} ${out}"
  fi
  if [ "$RUN_ONCE" = "1" ]; then
    printf '%s\n' "$out"
  fi
  return "$rc"
}

if [ "$RUN_ONCE" = "1" ]; then
  run_check
  exit $?
fi

# Single-instance lock (kernel releases flock automatically on crash or VM reboot)
if command -v flock >/dev/null 2>&1; then
  exec 9>"$GUARD_LOCK_FILE"
  if ! flock -n 9; then
    exit 0
  fi
  printf '%s\n' "$$" >&9
else
  if [ -f "$GUARD_LOCK_FILE" ]; then
    old_pid=$(cat "$GUARD_LOCK_FILE" 2>/dev/null || true)
    if [ -n "$old_pid" ] && kill -0 "$old_pid" 2>/dev/null; then
      exit 0
    fi
  fi
  printf '%s\n' "$$" > "$GUARD_LOCK_FILE"
fi

stop_requested=0
trap 'stop_requested=1' TERM INT

log_line "started local-guard (interval=${GUARD_INTERVAL_SECS}s job=${JOB_NAME:-unset})"

while [ "$stop_requested" -eq 0 ]; do
  run_check || true
  # Sleep in 1s chunks so SIGTERM exits promptly
  elapsed=0
  while [ "$stop_requested" -eq 0 ] && [ "$elapsed" -lt "$GUARD_INTERVAL_SECS" ]; do
    sleep 1
    elapsed=$((elapsed + 1))
  done
done

log_line "stopped local-guard"
