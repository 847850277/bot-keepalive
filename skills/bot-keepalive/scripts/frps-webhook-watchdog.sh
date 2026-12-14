#!/bin/bash
# External frps VPS watchdog that wakes Grok Bot on-demand via a Webhook-triggered Routine.
#
# Steady-state cost: 0 Grok Bot tokens (runs purely on your external VPS).
# Only sends a Webhook POST when the frp tunnel goes offline (VM frozen or rebooted),
# protected by 3 anti-burn safeguards:
#   1. Debounce:        requires FAIL_THRESHOLD consecutive failed probes (default: 3)
#   2. Cooldown:        waits at least COOLDOWN_SECS between wake calls (default: 900s = 15m)
#   3. Circuit breaker: stops calling after MAX_CONSECUTIVE_WAKES failed recoveries (default: 3)
#
# Usage:
#   frps-webhook-watchdog.sh [--config /etc/grok-watchdog.env] [--dry-run]
#
# Recommended crontab on your external frps VPS (runs every minute):
#   * * * * * /usr/local/bin/frps-webhook-watchdog.sh --config /etc/grok-watchdog.env
#
# Required env vars (put in /etc/grok-watchdog.env with chmod 600):
#   WEBHOOK_URL             Grok Bot Routine Webhook endpoint URL
#   WEBHOOK_SECRET          Routine Bearer key OR Standard Webhooks signing secret (whsec_...)
#
# Probe configuration:
#   PROBE_MODE              "tcp" (default), "ssh", "http", or "frps_api"
#   PROBE_HOST              Host to probe for tcp/ssh (default: 127.0.0.1)
#   PROBE_PORT              Forwarded frp port to probe for tcp/ssh (required for tcp/ssh)
#   PROBE_URL               URL to curl for http mode (required for http)
#   FRPS_API_URL            frps dashboard API URL (default: http://127.0.0.1:7500/api/proxy/tcp)
#   FRPS_PROXY_NAME         Exact proxy name in frps for frps_api mode (required for frps_api)
#   FRPS_API_USER           Optional basic auth username for frps dashboard API
#   FRPS_API_PASS           Optional basic auth password for frps dashboard API
#   PROBE_TIMEOUT_SECS      Probe timeout in seconds (default: 5)
#
# Auth & safety tuning:
#   WEBHOOK_AUTH_MODE       "auto" (default: whsec_* -> standard_webhooks, else bearer),
#                           "bearer", or "standard_webhooks"
#   FAIL_THRESHOLD          Consecutive failures before firing webhook (default: 3)
#   COOLDOWN_SECS           Minimum seconds between webhook calls (default: 900)
#   MAX_CONSECUTIVE_WAKES   Max wake attempts before tripping circuit breaker (default: 3)
#   STATE_FILE              State file path (default: /var/tmp/grok_frp_watchdog.state)
#   LOG_FILE                Log file path (default: /var/tmp/grok_frp_watchdog.log)
#   ALERT_CMD               Optional shell command run ONCE when circuit breaker trips
#   NODE_NAME               Optional label sent inside the webhook JSON payload (default: hostname)
set -euo pipefail

DRY_RUN="${DRY_RUN:-0}"
CONFIG_FILE="${CONFIG_FILE:-}"

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --config)
      CONFIG_FILE="${2:?--config requires a path}"
      shift 2
      ;;
    -h|--help)
      sed -n '2,43p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [ -n "$CONFIG_FILE" ]; then
  if [ ! -r "$CONFIG_FILE" ]; then
    echo "Config file not readable: $CONFIG_FILE" >&2
    exit 1
  fi
  # shellcheck disable=SC1090
  source "$CONFIG_FILE"
fi

WEBHOOK_URL="${WEBHOOK_URL:-}"
WEBHOOK_SECRET="${WEBHOOK_SECRET:-}"
WEBHOOK_AUTH_MODE="${WEBHOOK_AUTH_MODE:-auto}"

PROBE_MODE="${PROBE_MODE:-tcp}"
PROBE_HOST="${PROBE_HOST:-127.0.0.1}"
PROBE_PORT="${PROBE_PORT:-}"
PROBE_URL="${PROBE_URL:-}"
FRPS_API_URL="${FRPS_API_URL:-http://127.0.0.1:7500/api/proxy/tcp}"
FRPS_PROXY_NAME="${FRPS_PROXY_NAME:-}"
FRPS_API_USER="${FRPS_API_USER:-}"
FRPS_API_PASS="${FRPS_API_PASS:-}"
PROBE_TIMEOUT_SECS="${PROBE_TIMEOUT_SECS:-5}"

FAIL_THRESHOLD="${FAIL_THRESHOLD:-3}"
COOLDOWN_SECS="${COOLDOWN_SECS:-900}"
MAX_CONSECUTIVE_WAKES="${MAX_CONSECUTIVE_WAKES:-3}"
STATE_FILE="${STATE_FILE:-/var/tmp/grok_frp_watchdog.state}"
LOG_FILE="${LOG_FILE:-/var/tmp/grok_frp_watchdog.log}"
ALERT_CMD="${ALERT_CMD:-}"
NODE_NAME="${NODE_NAME:-$(hostname -s 2>/dev/null || echo frps-vps)}"

if [ "$DRY_RUN" != "1" ]; then
  : "${WEBHOOK_URL:?WEBHOOK_URL is required}"
  : "${WEBHOOK_SECRET:?WEBHOOK_SECRET is required}"
fi

mkdir -p "$(dirname "$STATE_FILE")" "$(dirname "$LOG_FILE")"

log_msg() {
  local line
  line="$(date -Is 2>/dev/null || date) [frps-watchdog] $1"
  printf '%s\n' "$line" >> "$LOG_FILE"
  if [ "$DRY_RUN" = "1" ]; then
    printf '%s\n' "$line"
  fi
}

# Prevent overlapping cron ticks
if command -v flock >/dev/null 2>&1; then
  exec 8>"${STATE_FILE}.lock"
  if ! flock -n 8; then
    exit 0
  fi
fi

probe_tcp() {
  : "${PROBE_PORT:?PROBE_PORT is required for tcp mode}"
  if command -v nc >/dev/null 2>&1; then
    nc -z -w "$PROBE_TIMEOUT_SECS" "$PROBE_HOST" "$PROBE_PORT" >/dev/null 2>&1
  else
    timeout "$PROBE_TIMEOUT_SECS" bash -c "exec 3<>/dev/tcp/\"\$1\"/\"\$2\"" _ "$PROBE_HOST" "$PROBE_PORT" >/dev/null 2>&1
  fi
}

probe_ssh() {
  : "${PROBE_PORT:?PROBE_PORT is required for ssh mode}"
  timeout "$PROBE_TIMEOUT_SECS" bash -c '
    exec 7<>"/dev/tcp/$1/$2" 2>/dev/null || exit 1
    IFS= read -r -t "$3" banner <&7 || exit 1
    exec 7<&- 7>&- 2>/dev/null || true
    [[ "$banner" == SSH-* ]]
  ' _ "$PROBE_HOST" "$PROBE_PORT" "$PROBE_TIMEOUT_SECS" >/dev/null 2>&1
}

probe_http() {
  : "${PROBE_URL:?PROBE_URL is required for http mode}"
  curl -fsS --max-time "$PROBE_TIMEOUT_SECS" "$PROBE_URL" >/dev/null 2>&1
}

probe_frps_api() {
  : "${FRPS_PROXY_NAME:?FRPS_PROXY_NAME is required for frps_api mode}"
  local resp
  local curl_args=(-fsS --max-time "$PROBE_TIMEOUT_SECS")
  if [ -n "$FRPS_API_USER" ]; then
    curl_args+=(-u "${FRPS_API_USER}:${FRPS_API_PASS}")
  fi
  resp=$(curl "${curl_args[@]}" "$FRPS_API_URL" 2>/dev/null) || return 1

  if command -v python3 >/dev/null 2>&1; then
    printf '%s' "$resp" | python3 -c '
import json, sys
target = sys.argv[1]
data = json.load(sys.stdin)
for item in data.get("proxies", []):
    if item.get("name") == target and item.get("status") == "online":
        sys.exit(0)
sys.exit(1)
' "$FRPS_PROXY_NAME"
  else
    # Fallback without python3: match proxy object containing both target name and online status
    printf '%s' "$resp" | tr '{}' '\n' | grep -F "\"name\":\"${FRPS_PROXY_NAME}\"" | grep -qF '"status":"online"'
  fi
}

run_probe() {
  case "$PROBE_MODE" in
    tcp)      probe_tcp ;;
    ssh)      probe_ssh ;;
    http)     probe_http ;;
    frps_api) probe_frps_api ;;
    *)
      echo "Unsupported PROBE_MODE: $PROBE_MODE (expected tcp|ssh|http|frps_api)" >&2
      exit 2
      ;;
  esac
}

compute_standard_webhook_sig() {
  local msg_id="$1" ts="$2" body="$3" secret="$4"
  local raw_b64="${secret#whsec_}"
  if command -v python3 >/dev/null 2>&1; then
    python3 -c '
import base64, hashlib, hmac, sys
msg_id, ts, body, raw_b64 = sys.argv[1:5]
key = base64.b64decode(raw_b64)
signed = f"{msg_id}.{ts}.{body}".encode("utf-8")
sig = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode("ascii")
print(f"v1,{sig}")
' "$msg_id" "$ts" "$body" "$raw_b64"
  else
    local key_hex
    key_hex=$(printf '%s' "$raw_b64" | base64 -d | od -An -tx1 | tr -d ' \n')
    local sig
    sig=$(printf '%s.%s.%s' "$msg_id" "$ts" "$body" \
      | openssl dgst -sha256 -mac HMAC -macopt "hexkey:${key_hex}" -binary \
      | base64 | tr -d '\n')
    printf 'v1,%s\n' "$sig"
  fi
}

send_webhook() {
  local fail_count="$1" wake_attempt="$2" now="$3"
  local payload
  payload=$(printf '{"source":"frps-watchdog","node":"%s","probe_mode":"%s","fail_count":%s,"wake_attempt":%s,"timestamp":%s}' \
    "$NODE_NAME" "$PROBE_MODE" "$fail_count" "$wake_attempt" "$now")

  local auth_mode="$WEBHOOK_AUTH_MODE"
  if [ "$auth_mode" = "auto" ]; then
    if [[ "$WEBHOOK_SECRET" == whsec_* ]]; then
      auth_mode="standard_webhooks"
    else
      auth_mode="bearer"
    fi
  fi

  local headers=(-H "Content-Type: application/json")
  if [ "$auth_mode" = "standard_webhooks" ]; then
    local msg_id sig
    msg_id="msg_${now}_${RANDOM}_$$"
    sig=$(compute_standard_webhook_sig "$msg_id" "$now" "$payload" "$WEBHOOK_SECRET")
    headers+=(
      -H "webhook-id: ${msg_id}"
      -H "webhook-timestamp: ${now}"
      -H "webhook-signature: ${sig}"
    )
  elif [ "$auth_mode" = "bearer" ]; then
    headers+=(-H "Authorization: Bearer ${WEBHOOK_SECRET}")
  else
    echo "Unsupported WEBHOOK_AUTH_MODE: $auth_mode" >&2
    return 2
  fi

  if [ "$DRY_RUN" = "1" ]; then
    log_msg "[DRY-RUN] would POST auth=${auth_mode} url=${WEBHOOK_URL:-<unset>} payload=${payload}"
    return 0
  fi

  local http_code
  http_code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 -X POST "$WEBHOOK_URL" \
    "${headers[@]}" -d "$payload" 2>/dev/null) || return 1

  if [ "${http_code:-0}" -ge 200 ] && [ "${http_code:-0}" -lt 300 ]; then
    log_msg "webhook accepted (http=${http_code}, auth=${auth_mode}, fail_count=${fail_count}, wake_attempt=${wake_attempt})"
    return 0
  else
    log_msg "webhook rejected (http=${http_code}, auth=${auth_mode})"
    return 1
  fi
}

# Read persisted state
fail_count=0
last_wake_ts=0
wake_count=0
breaker_notified=0
if [ -f "$STATE_FILE" ]; then
  read -r fail_count last_wake_ts wake_count breaker_notified < "$STATE_FILE" || true
  fail_count="${fail_count:-0}"
  last_wake_ts="${last_wake_ts:-0}"
  wake_count="${wake_count:-0}"
  breaker_notified="${breaker_notified:-0}"
fi

write_state() {
  local tmp="${STATE_FILE}.tmp.$$"
  printf '%s %s %s %s\n' "$fail_count" "$last_wake_ts" "$wake_count" "$breaker_notified" > "$tmp"
  mv -f "$tmp" "$STATE_FILE"
}

if run_probe; then
  if [ "$fail_count" -gt 0 ] || [ "$wake_count" -gt 0 ]; then
    log_msg "recovered (mode=${PROBE_MODE}, previous_fails=${fail_count}, previous_wakes=${wake_count})"
  fi
  fail_count=0
  last_wake_ts=0
  wake_count=0
  breaker_notified=0
  write_state
  exit 0
fi

fail_count=$((fail_count + 1))
now=$(date +%s)

if [ "$fail_count" -lt "$FAIL_THRESHOLD" ]; then
  log_msg "probe failed (${fail_count}/${FAIL_THRESHOLD}, mode=${PROBE_MODE}) - waiting for debounce"
  write_state
  exit 0
fi

if [ "$wake_count" -ge "$MAX_CONSECUTIVE_WAKES" ]; then
  if [ "$breaker_notified" -eq 0 ]; then
    log_msg "circuit breaker tripped after ${wake_count} wake attempts (fails=${fail_count}); pausing webhook calls until recovery"
    if [ -n "$ALERT_CMD" ] && [ "$DRY_RUN" != "1" ]; then
      bash -c "$ALERT_CMD" >/dev/null 2>&1 || true
    fi
    breaker_notified=1
  fi
  write_state
  exit 0
fi

since_last=$((now - last_wake_ts))
if [ "$last_wake_ts" -gt 0 ] && [ "$since_last" -lt "$COOLDOWN_SECS" ]; then
  remaining=$((COOLDOWN_SECS - since_last))
  log_msg "probe still failing (fails=${fail_count}); cooldown active (${remaining}s remaining)"
  write_state
  exit 0
fi

next_attempt=$((wake_count + 1))
if send_webhook "$fail_count" "$next_attempt" "$now"; then
  last_wake_ts="$now"
  wake_count="$next_attempt"
else
  log_msg "webhook request failed (fails=${fail_count}); will retry on next tick"
fi

write_state
exit 0
