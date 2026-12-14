#!/bin/bash
# Reusable 3-layer health-check & self-heal helper for Grok Bot (Webhook/Routine + local 0-token guard):
#   Layer 1a: Wrapper/service process death (e.g. after VM reboot/recreate) -> runs START_SCRIPT
#   Layer 1b: Optional frpc liveness check (FRPC_MATCH_PATTERN) -> runs FRPC_START_SCRIPT (default: START_SCRIPT)
#   Layer 2:  Optional wedged-tunnel detection (process alive, HTTP/2 connection pool stuck on
#             half-open blackholed TCP sockets) -> kills ONLY the leaf binary PID so wrapper respawns
#   Layer 3:  Boot-aware watcher.lock verification -> clears stale lock & outputs WAKE_PARENT
#             (skipped when --local-only or LOCAL_ONLY=1 is set)
#
# Usage:
#   check-and-heal.sh [--local-only]
#
# Env vars:
#   JOB_NAME                Registry name under ~/.keepalive/jobs/ (required)
#   START_SCRIPT            Idempotent restart script to run if the wrapper is dead (required)
#   MATCH_PATTERN           Substring expected in wrapper /proc/$pid/cmdline against PID reuse (optional)
#   FRPC_MATCH_PATTERN      Substring expected in frpc /proc/$pid/cmdline (optional; enables Layer 1b)
#   FRPC_START_SCRIPT       Idempotent restart script for frpc (optional; defaults to START_SCRIPT)
#   STALE_LOCK_SECS         Max allowed watcher.lock age in seconds (default: 180)
#   LEAF_CMDLINE_EXACT      Pipe-joined exact argv of leaf binary for dead-tunnel recycling, e.g.
#                           "agy|remote-control|serve|" (optional; enables Layer 2 when set with CLI_LOG_LINK)
#   CLI_LOG_LINK            Path to active CLI log / symlink, e.g. "$HOME/.gemini/antigravity-cli/cli.log" (optional)
#   MAX_RECONNECT_FAILS     Consecutive "Connection status: Failed before open" before recycle (default: 4)
#   STUCK_RETRANS_THRESHOLD TCP :443 Send-Q>0 retransmit count while disconnected before recycle (default: 6)
#   LOCAL_ONLY              Set to 1 (or pass --local-only) to run Layers 1-2 only without touching watcher.lock
#
# Output: one-line JSON
#   Full mode:
#     Exit 0 -> {"action":"NONE", ...}        (Routine exits silently)
#     Exit 1 -> {"action":"WAKE_PARENT", ...} (Routine calls WakeParent to restart watcher relay)
#   Local-only mode (--local-only / LOCAL_ONLY=1):
#     Exit 0 -> healthy or healed locally (watcher:"skipped", action:"NONE")
#     Exit 1 -> local heal failed (job/frpc/tunnel failed)
set -euo pipefail

LOCAL_ONLY="${LOCAL_ONLY:-0}"
for arg in "$@"; do
  case "$arg" in
    --local-only) LOCAL_ONLY=1 ;;
    -h|--help)
      sed -n '2,35p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "Unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

JOB_NAME="${JOB_NAME:?JOB_NAME is required}"
START_SCRIPT="${START_SCRIPT:?START_SCRIPT is required}"
MATCH_PATTERN="${MATCH_PATTERN:-}"
FRPC_MATCH_PATTERN="${FRPC_MATCH_PATTERN:-}"
FRPC_START_SCRIPT="${FRPC_START_SCRIPT:-$START_SCRIPT}"
STALE_LOCK_SECS="${STALE_LOCK_SECS:-180}"
LEAF_CMDLINE_EXACT="${LEAF_CMDLINE_EXACT:-}"
CLI_LOG_LINK="${CLI_LOG_LINK:-}"
MIN_SERVE_AGE_SECS="${MIN_SERVE_AGE_SECS:-90}"
MAX_RECONNECT_FAILS="${MAX_RECONNECT_FAILS:-4}"
STUCK_RETRANS_THRESHOLD="${STUCK_RETRANS_THRESHOLD:-6}"

KEEPALIVE_DIR="${HOME}/.keepalive"
JOB_REG="${KEEPALIVE_DIR}/jobs/${JOB_NAME}"
LOCK_FILE="${KEEPALIVE_DIR}/watcher.lock"

CUR_BOOT_ID=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo "unknown")
UPTIME_SINCE=$(uptime -s 2>/dev/null || echo "unknown")
NOW=$(date +%s)

is_job_pid_alive() {
  local pid="$1"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null || return 1
  if [ -n "$MATCH_PATTERN" ]; then
    [ -r "/proc/$pid/cmdline" ] || return 1
    tr '\0' ' ' < "/proc/$pid/cmdline" | grep -qF "$MATCH_PATTERN"
  fi
}

find_matching_pid() {
  local pattern="$1"
  [ -n "$pattern" ] || return 1
  local p cmd
  for p in /proc/[0-9]*; do
    p="${p#/proc/}"
    if [ "$p" = "$$" ] || [ "$p" = "$PPID" ] || [ "$p" = "${BASHPID:-}" ]; then
      continue
    fi
    [ -r "/proc/$p/cmdline" ] || continue
    cmd=$(tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null || true)
    [[ "$cmd" == *"FRPC_MATCH_PATTERN="* ]] && continue
    [[ "$cmd" == *"check-and-heal.sh"* || "$cmd" == *"local-guard.sh"* ]] && continue
    if [[ "$cmd" == *"$pattern"* ]]; then
      echo "$p"
      return 0
    fi
  done
  return 1
}

find_leaf_serve_pid() {
  [ -n "$LEAF_CMDLINE_EXACT" ] || return 1
  local p cmd
  for p in /proc/[0-9]*; do
    p="${p#/proc/}"
    [ -r "/proc/$p/cmdline" ] || continue
    cmd=$(tr '\0' '|' < "/proc/$p/cmdline" 2>/dev/null || true)
    if [ "$cmd" = "$LEAF_CMDLINE_EXACT" ] || [[ "$cmd" == */"$LEAF_CMDLINE_EXACT" ]]; then
      echo "$p"
      return 0
    fi
  done
  return 1
}

max_stuck_retrans_for_pid() {
  local pid="$1"
  ss -tnpo '( dport = :443 )' 2>/dev/null | awk -v target="pid=${pid}," '
    $1 == "ESTAB" && $3 + 0 > 0 && index($0, target) > 0 {
      if (match($0, /timer:\(on,[^,]+,[0-9]+\)/)) {
        t = substr($0, RSTART, RLENGTH)
        sub(/^timer:\(on,[^,]+,/, "", t)
        sub(/\)$/, "", t)
        if (t + 0 > max_r) max_r = t + 0
      }
    }
    END { print max_r + 0 }
  '
}

inspect_cli_log_tunnel() {
  local pid="$1" log_file="$2"
  [ -r "$log_file" ] || { echo "0 unknown 0"; return 0; }
  awk -v pid_pat="Starting language server process with pid ${pid}" '
    index($0, pid_pat) > 0 {
      after = substr($0, index($0, pid_pat) + length(pid_pat), 1)
      if (after == "" || after ~ /[^0-9]/) pid_matched = 1
    }
    /Connection status: Connected/ {
      state = "connected"
      fails = 0
    }
    /Connection ended due to / || /Connection ended with error:/ || /No inbound traffic from server/ {
      if (state == "connected") state = "disconnected"
    }
    /Connection status: Failed before open/ {
      state = "disconnected"
      fails++
    }
    END {
      if (state == "") state = "starting"
      printf "%d %s %d\n", pid_matched + 0, state, fails + 0
    }
  ' "$log_file"
}

# 1. Verify registered job wrapper is alive; auto-heal via START_SCRIPT if dead (e.g., after VM reboot)
job_status="ok"
job_pid=0

if [ -f "$JOB_REG" ]; then
  read -r reg_pid _dir < "$JOB_REG" || true
  if is_job_pid_alive "${reg_pid:-}"; then
    job_pid="$reg_pid"
  fi
fi

if [ "$job_pid" -eq 0 ]; then
  start_out=$("$START_SCRIPT" 2>&1) || true
  sleep 2
  if [ -f "$JOB_REG" ]; then
    read -r reg_pid _dir < "$JOB_REG" || true
    if is_job_pid_alive "${reg_pid:-}"; then
      job_pid="$reg_pid"
      if printf '%s' "$start_out" | grep -q '^already running'; then
        job_status="re_registered"
      else
        job_status="restarted"
      fi
    else
      job_status="failed"
    fi
  else
    job_status="failed"
  fi
fi

# 1b. Optional frpc liveness check (prevents silent frpc crash from causing false external webhook storms)
frpc_status="skipped"
frpc_pid=0

if [ -n "$FRPC_MATCH_PATTERN" ]; then
  frpc_pid=$(find_matching_pid "$FRPC_MATCH_PATTERN" || echo 0)
  if [ "$frpc_pid" -gt 0 ]; then
    frpc_status="ok"
  else
    "$FRPC_START_SCRIPT" >/dev/null 2>&1 || true
    sleep 2
    frpc_pid=$(find_matching_pid "$FRPC_MATCH_PATTERN" || echo 0)
    if [ "$frpc_pid" -gt 0 ]; then
      frpc_status="restarted"
    else
      frpc_status="failed"
    fi
  fi
fi

# 2. Optional wedged-tunnel check (kills ONLY leaf binary PID so wrapper respawns fresh sockets)
tunnel_status="ok"
serve_pid=0

if [ -n "$LEAF_CMDLINE_EXACT" ] && [ -n "$CLI_LOG_LINK" ] && { [ "$job_status" = "ok" ] || [ "$job_status" = "re_registered" ]; }; then
  serve_pid=$(find_leaf_serve_pid || echo 0)
  if [ "$serve_pid" -gt 0 ]; then
    serve_age=$(ps -o etimes= -p "$serve_pid" 2>/dev/null | tr -d ' ' || echo 0)
    cli_log=$(readlink -f "$CLI_LOG_LINK" 2>/dev/null || true)

    if [ "${serve_age:-0}" -ge "$MIN_SERVE_AGE_SECS" ] && [ -n "$cli_log" ] && [ -r "$cli_log" ]; then
      read -r pid_matched conn_state fail_count < <(inspect_cli_log_tunnel "$serve_pid" "$cli_log")
      stuck_retrans=$(max_stuck_retrans_for_pid "$serve_pid")

      recycle_reason=""
      if [ "$pid_matched" -eq 1 ]; then
        if [ "$fail_count" -ge "$MAX_RECONNECT_FAILS" ]; then
          recycle_reason="failed_before_open=${fail_count}"
        elif [ "$conn_state" = "disconnected" ] && [ "$stuck_retrans" -ge "$STUCK_RETRANS_THRESHOLD" ]; then
          recycle_reason="stuck_socket_retrans=${stuck_retrans}"
        fi
      fi

      if [ -n "$recycle_reason" ]; then
        kill -TERM "$serve_pid" 2>/dev/null || true
        for _ in $(seq 1 16); do
          kill -0 "$serve_pid" 2>/dev/null || break
          sleep 0.5
        done
        if kill -0 "$serve_pid" 2>/dev/null; then
          kill -KILL "$serve_pid" 2>/dev/null || true
        fi

        new_serve_pid=0
        for _ in $(seq 1 24); do
          sleep 0.5
          cand=$(find_leaf_serve_pid || echo 0)
          if [ "$cand" -gt 0 ] && [ "$cand" -ne "$serve_pid" ]; then
            new_serve_pid="$cand"
            break
          fi
        done

        if [ "$new_serve_pid" -gt 0 ]; then
          serve_pid="$new_serve_pid"
          tunnel_status="recycled"
        else
          tunnel_status="recycle_failed"
          job_status="failed"
        fi
      fi
    fi
  fi
fi

# 3. Verify watcher.lock (boot_id-aware, immune to post-reboot snapshot-restore mtime spoofing)
#    Skipped in --local-only mode so the 0-token local guard never touches watcher.lock or requests WAKE_PARENT.
watcher_status="skipped"
if [ "$LOCAL_ONLY" != "1" ]; then
  watcher_status="ok"
  if [ ! -f "$LOCK_FILE" ]; then
    watcher_status="missing"
  else
    lock_size=$(stat -c %s "$LOCK_FILE" 2>/dev/null || echo 0)
    lock_mtime=$(stat -c %Y "$LOCK_FILE" 2>/dev/null || echo 0)
    lock_age=$((NOW - lock_mtime))

    if [ "$lock_size" -gt 0 ]; then
      read -r lock_boot_id lock_ts < "$LOCK_FILE" || true
      if [ "${lock_boot_id:-}" != "$CUR_BOOT_ID" ]; then
        watcher_status="stale_boot"
        rm -f "$LOCK_FILE"
      elif [ -z "${lock_ts:-}" ] || [ $((NOW - lock_ts)) -gt "$STALE_LOCK_SECS" ]; then
        watcher_status="stale_timeout"
        rm -f "$LOCK_FILE"
      else
        watcher_status="ok"
      fi
    else
      if [ "$lock_age" -gt "$STALE_LOCK_SECS" ]; then
        watcher_status="stale_timeout"
        rm -f "$LOCK_FILE"
      else
        sleep 7
        lock_mtime2=$(stat -c %Y "$LOCK_FILE" 2>/dev/null || echo 0)
        if [ "$lock_mtime2" -gt "$lock_mtime" ]; then
          watcher_status="ok"
        elif [ "$job_status" = "restarted" ]; then
          watcher_status="stale_reboot"
          rm -f "$LOCK_FILE"
        elif [ "$lock_age" -le 90 ]; then
          watcher_status="ok_turn_gap"
        else
          watcher_status="stale_timeout"
          rm -f "$LOCK_FILE"
        fi
      fi
    fi
  fi
fi

action="NONE"
exit_code=0
if [ "$LOCAL_ONLY" = "1" ]; then
  if [ "$job_status" = "failed" ] || [ "$frpc_status" = "failed" ] || [ "$tunnel_status" = "recycle_failed" ]; then
    exit_code=1
  fi
else
  if [ "$job_status" != "ok" ] || [ "$frpc_status" = "failed" ] || [ "$tunnel_status" = "recycle_failed" ] || [[ "$watcher_status" != ok* ]]; then
    action="WAKE_PARENT"
    exit_code=1
  fi
fi

printf '{"action":"%s","job":"%s","frpc":"%s","tunnel":"%s","watcher":"%s","job_pid":%s,"frpc_pid":%s,"serve_pid":%s,"boot_id":"%s","uptime_since":"%s"}\n' \
  "$action" "$job_status" "$frpc_status" "$tunnel_status" "$watcher_status" "$job_pid" "$frpc_pid" "$serve_pid" "$CUR_BOOT_ID" "$UPTIME_SINCE"
exit "$exit_code"
