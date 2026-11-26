#!/bin/bash
# Reusable health-check & self-heal helper for Grok Bot Routine + bot-keepalive.
#
# Usage (env vars):
#   JOB_NAME       Registry name under ~/.keepalive/jobs/ (required)
#   START_SCRIPT   Idempotent restart script to run if the job is dead (required)
#   MATCH_PATTERN  Substring expected in /proc/$pid/cmdline to prevent PID-reuse false positives (optional)
#   STALE_LOCK_SECS Max allowed watcher.lock age in seconds (default: 180)
#
# Output: one-line JSON
#   Exit 0 -> {"action":"NONE", ...}        (Routine exits silently)
#   Exit 1 -> {"action":"WAKE_PARENT", ...} (Routine calls WakeParent to restart watcher relay)
set -euo pipefail

JOB_NAME="${JOB_NAME:?JOB_NAME is required}"
START_SCRIPT="${START_SCRIPT:?START_SCRIPT is required}"
MATCH_PATTERN="${MATCH_PATTERN:-}"
STALE_LOCK_SECS="${STALE_LOCK_SECS:-180}"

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

# 1. Verify registered job is alive; auto-heal via START_SCRIPT if dead (e.g., after VM reboot)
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

# 2. Verify watcher.lock (boot_id-aware, immune to post-reboot snapshot-restore mtime spoofing)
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
    # Legacy 0-byte touch lock: probe 7s to verify mtime advances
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

action="NONE"
exit_code=0
if [ "$job_status" != "ok" ] || [[ "$watcher_status" != ok* ]]; then
  action="WAKE_PARENT"
  exit_code=1
fi

printf '{"action":"%s","job":"%s","watcher":"%s","job_pid":%s,"boot_id":"%s","uptime_since":"%s"}\n' \
  "$action" "$job_status" "$watcher_status" "$job_pid" "$CUR_BOOT_ID" "$UPTIME_SINCE"
exit "$exit_code"
