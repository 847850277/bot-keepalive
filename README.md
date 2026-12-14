# bot-keepalive

**Keep your [Grok Bot](https://x.ai/bot) cloud computer awake while long jobs run, for the fewest tokens possible — with 0-token local self-healing and on-demand `frp` + Webhook recovery.**

One low-effort watcher subagent (~1.8M tokens/day) + a **0-token local guard** + an external **`frps` → Grok Bot Webhook** watchdog (**0 tokens/day steady state**, ~1–3 min freeze/reboot recovery).

[中文说明](#中文说明)

---

## The problem

Grok Bot puts its cloud computer to sleep after about 5 minutes of "idle". If no agent is in a conversation and you don't have the remote desktop open, the computer counts as idle, **even if it's running background jobs**. The whole machine freezes, `nohup`, `tmux`, and `frpc` included.

On top of that, platform maintenance can **reboot/recreate the VM**, a long-lived tunnel (e.g., `agy remote-control serve`) can wedge on a **half-open blackholed `:443` TCP socket** while its process stays alive, and **frequent scheduled Routines burn huge quota** (a 15-minute Routine starts 96 fresh bot runs/day ≈ 2.3M–3.1M tokens/day — more than the keepalive watcher itself!).

## The fix (Plan A: 0-Token Self-Healing + Webhook Wake)

```text
[Grok Bot Cloud Computer]                          [External frps VPS — 0 tokens]
  ├── bot-keepalive watcher (low effort, ~13m)
  ├── Your service wrapper (e.g. agy)
  ├── frpc  <===================================>  frps + frps-webhook-watchdog.sh (1-min cron)
  └── local-guard.sh (60s loop, 0 tokens)                 │
       └─ check-and-heal.sh --local-only                  │ only when frp stays down >= 3 min
          • Layer 1a: restart dead wrapper                ▼ HTTP POST (debounce + cooldown + breaker)
          • Layer 1b: restart dead frpc            [xAI / Grok Bot Webhook Trigger URL]
          • Layer 2:  kill wedged leaf PID                │ unfreezes / boots VM
                                                          ▼
                                                   [Webhook-triggered Routine — 0 tokens idle]
                                                     └─ check-and-heal.sh (full mode)
                                                        └─ WakeParent -> main session resumes relay
```

1. **Prevent 5-min idle suspension:** Start detached jobs (`setsid nohup …`) registered in `~/.keepalive/jobs/`. Run **one** global low-effort watcher subagent that blocks on a 12-minute Shell poll loop (writing `<boot_id> <unix_ts>` into `~/.keepalive/watcher.lock` every 5s) and relays every 3 waits (~39 min) to stay under Grok Bot's 50-minute subagent limit.
   - **Tip (prevent context snowball):** Keep a **dedicated relay-only main session** and rotate to a fresh empty chat every 1–2 days. Because 39 min exceeds prompt cache TTL, an old chat with 100k+ history burns millions of extra tokens per day on cold prefills.
2. **0-token local self-healing (`scripts/local-guard.sh`):** Runs `check-and-heal.sh --local-only` every 60 seconds inside the cloud computer (single-instance via `flock`, automatic log rotation). Handles wrapper crashes, `frpc` crashes, and wedged `:443` tunnels (leaf-PID-only recycling) within **≤ 60 seconds for 0 Grok Bot tokens**.
3. **0-token external freeze/reboot detection (`scripts/frps-webhook-watchdog.sh`):** Runs via 1-minute `cron` on your external `frps` VPS.
   - While healthy (99.9% of the time): **0 Grok Bot calls, 0 tokens**.
   - When the VM freezes or reboots, `frpc` freezes/dies → `frp` disconnects → external VPS POSTs directly to **xAI's cloud Webhook Trigger URL** (bypassing `frp`) to unfreeze/boot the VM and run `check-and-heal.sh`.
   - Built-in safeguards: **debounce** (`FAIL_THRESHOLD=3`), **cooldown** (`COOLDOWN_SECS=900`), **circuit breaker** (`MAX_CONSECUTIVE_WAKES=3` + optional `ALERT_CMD`), and auto-detection for both **Bearer Token** and **`whsec_` Standard Webhooks HMAC-SHA256**.
4. **No external VPS?** Pair `local-guard.sh` (still 0-token ≤ 60s Layer 1/2 recovery) with a **60-minute** scheduled Routine instead of 15 minutes (cuts Routine token burn by 75%).

## Cost comparison

| Strategy | Keeps VM awake | Layer-2 tunnel recovery | Freeze / reboot recovery | Self-heal Routine cost | Total est. daily tokens |
|---|---|---|---|---|---|
| Scheduled Routine every 5 min | No (freezes between runs) | 5–30 min | 5–30 min | Very high | Highest |
| `bot-keepalive` + 15m Scheduled Routine | Yes | ≤ 15 min | ≤ 15 min | ~2.3M–3.1M / day (96 runs) | ~4.1M–4.9M+ / day |
| `bot-keepalive` + `local-guard` + 60m Routine | Yes | **≤ 60 sec (0 tokens)** | ≤ 60 min | ~0.6M–0.8M / day (24 runs) | ~2.4M–2.6M / day |
| **`bot-keepalive` + Plan A (`local-guard` + `frps` Webhook)** | **Yes** | **≤ 60 sec (0 tokens)** | **~1–3 min** | **≈ 0 / day (on-demand only)** | **~1.8M / day** *(+ lean relay chat)* |

## Scripts included

- [`skills/bot-keepalive/scripts/check-and-heal.sh`](skills/bot-keepalive/scripts/check-and-heal.sh) — Core 3-layer health-check & self-heal helper (`--local-only` for Layers 1a/1b/2, full mode for Webhook/Routine Layer 3 + `WAKE_PARENT`).
- [`skills/bot-keepalive/scripts/local-guard.sh`](skills/bot-keepalive/scripts/local-guard.sh) — 0-token local background daemon (`flock` single-instance, 60s loop, log rotation, `--once` test mode).
- [`skills/bot-keepalive/scripts/frps-webhook-watchdog.sh`](skills/bot-keepalive/scripts/frps-webhook-watchdog.sh) — External `frps` VPS watchdog (`tcp`/`ssh`/`http`/`frps_api` probes, Bearer & `whsec_` HMAC auth, debounce + cooldown + circuit breaker, `--dry-run`).

## Quick Start (Plan A)

### 1. Inside Grok Bot Cloud Computer (`START_SCRIPT` example)

Make your `START_SCRIPT` idempotently start (1) your service wrapper, (2) `frpc`, and (3) `local-guard.sh`:

```bash
#!/bin/bash
set -euo pipefail
mkdir -p ~/.keepalive/jobs ~/.keepalive/ended

# 1) Start your service wrapper (example: agy remote-control)
if ! pgrep -f "agy-wrapper.sh" >/dev/null 2>&1; then
  setsid nohup /path/to/agy-wrapper.sh > ~/.keepalive/agy-wrapper.log 2>&1 < /dev/null &
  echo "$! $HOME" > ~/.keepalive/jobs/agy
fi

# 2) Start frpc (connects to your external frps)
if ! pgrep -f "frpc -c /path/to/frpc.toml" >/dev/null 2>&1; then
  setsid nohup /usr/local/bin/frpc -c /path/to/frpc.toml > ~/.keepalive/frpc.log 2>&1 < /dev/null &
fi

# 3) Start 0-token local Layer-1/2 guard (flock makes duplicate calls safe no-ops)
JOB_NAME="agy" \
START_SCRIPT="/path/to/start.sh" \
MATCH_PATTERN="agy-wrapper.sh" \
FRPC_MATCH_PATTERN="frpc -c /path/to/frpc.toml" \
LEAF_CMDLINE_EXACT="agy|remote-control|serve|" \
CLI_LOG_LINK="$HOME/.gemini/antigravity-cli/cli.log" \
setsid nohup /path/to/scripts/local-guard.sh >/dev/null 2>&1 < /dev/null &
```

### 2. In your Grok Bot relay main session (create Webhook Routine)

Ask Grok Bot in your **dedicated relay main session**:
> Create a routine named `keepalive-webhook-heal` with a **Webhook trigger** (no schedule). When triggered, run `check-and-heal.sh` with my env vars. If `"action":"NONE"` (exit 0), exit silently. If `"action":"WAKE_PARENT"` (exit 1), call `WakeParent` with the JSON output so this main session immediately resumes the `bot-keepalive` watcher relay.

Open the **Grok desktop app** → Routine details → **Webhook** section, and copy the **Webhook URL** and **Key / Signing Secret**.

### 3. On your external `frps` VPS

Create `/etc/grok-watchdog.env` (`chmod 600`):

```bash
WEBHOOK_URL="https://..."
WEBHOOK_SECRET="your_bearer_key_or_whsec_secret"
PROBE_MODE="ssh"          # tcp | ssh | http | frps_api (ssh catches frozen VMs in 5s!)
PROBE_HOST="127.0.0.1"
PROBE_PORT="2222"         # your frp-forwarded port on the VPS
FAIL_THRESHOLD=3          # 3 consecutive failed ticks (~3 min)
COOLDOWN_SECS=900         # 15 min cooldown between wakes
MAX_CONSECUTIVE_WAKES=3   # circuit breaker after 3 failed wake attempts
```

Test with `--dry-run`, then add to `crontab -e`:

```cron
* * * * * /usr/local/bin/frps-webhook-watchdog.sh --config /etc/grok-watchdog.env
```

## Install skill

Send your Grok Bot the branch link to `SKILL.md` and ask it to save it as a skill:

```
https://github.com/847850277/bot-keepalive/blob/feat/webhook-frp-keepalive/skills/bot-keepalive/SKILL.md
```

---

## 中文说明

**Grok Bot 云电脑防休眠 + 0-Token 本地巡检自愈 + 外网 `frps` Webhook 按需唤醒（方案 A）。**

相比传统“每 15 分钟定时 Routine 轮询”（每天空跑 96 次、额外烧掉 ~2.3M–3.1M tokens/天，比保活 watcher 本身还贵），本分支把自愈拆成**平时 0 Token 消耗、故障分钟级拉起**的极简组合：

### 整体架构（各司其职，不重复烧额度）

```text
[Grok Bot 云电脑]                                  [外网 frps VPS — 0 Token]
  ├── bot-keepalive watcher（low effort，约 13 分钟/轮）
  ├── 业务进程（如 agy remote-control wrapper）
  ├── frpc  <===================================>  frps + frps-webhook-watchdog.sh（每分钟 cron）
  └── local-guard.sh（60 秒本地循环，0 Token）             │
       └─ check-and-heal.sh --local-only                  │ 仅当 frp 连续断开 ≥ 3 分钟
          • Layer 1a：业务 wrapper 挂了 -> 自动拉起         ▼ 公网直连 POST（防抖 + 冷却 + 熔断）
          • Layer 1b：frpc 挂了 -> 自动拉起         [xAI / Grok Bot 官方 Webhook URL]
          • Layer 2：agy :443 隧道假死 -> 仅杀 leaf PID    │ 平台自动解冻 / 拉起云电脑
                                                          ▼
                                                   [Webhook 触发 Routine — 平时 0 Token]
                                                     └─ check-and-heal.sh（全量模式）
                                                        └─ WakeParent 唤醒主会话续上保活接力
```

### 为什么这套最省 Token 又最稳？

1. **防休眠（~1.8M tokens/天）**：沿用单全局 low-effort watcher + 39 分钟接力 + `boot_id` 锁防假鲜活。
   - **主会话防雪球（极重要）**：每 39 分钟唤醒主会话超过 Prompt Cache 有效期，属于全量冷 prefill；务必使用**专用于接力的干净主会话**，且**每 1~2 天换一次空会话**（在新会话重建 Webhook Routine 以更新 `WakeParent` 目标）。
2. **本地 0-Token 巡检（[`scripts/local-guard.sh`](skills/bot-keepalive/scripts/local-guard.sh)）**：
   - 在云电脑后台每 60 秒调用 `check-and-heal.sh --local-only`（`flock` 防多开、日志超过 5 MB 自动轮转）。
   - 遇到业务进程崩溃、`frpc` 意外退出、或 `agy remote-control serve` 半开 `:443` 隧道假死（`Failed before open` / `Send-Q` 高重传），**本地 60 秒内直接精确自愈，全程 0 Token，不惊动 Grok Bot**。
3. **外网 `frps` 看门狗 → Webhook 唤醒（[`scripts/frps-webhook-watchdog.sh`](skills/bot-keepalive/scripts/frps-webhook-watchdog.sh)）**：
   - 跑在你外网 `frps` VPS 上（每分钟 cron），支持 `tcp` / `ssh`（5 秒识别整机冻结，无需等 90 秒 `heartbeatTimeout`）/ `http` / `frps_api` 四种探活。
   - 正常在线时 **0 次调用、0 Token**；一旦云电脑冻结或重启导致 `frp` 断开，VPS 直接向 **xAI 云端 Webhook URL** 发 `POST`（不经过 `frp`）唤醒云电脑。
   - 自动识别 **Bearer Token** 与 **`whsec_` Standard Webhooks HMAC-SHA256** 签名，内置 **防抖（连续失败 3 次）+ 冷却（15 分钟）+ 熔断（连续唤醒 3 次失败停发并可触发 `ALERT_CMD` 告警）**，绝不会连环打爆额度。
4. **如果没有外网 VPS**：仍然建议在云电脑本地跑 `local-guard.sh`（0 Token 60 秒内自愈假死隧道），服务端定时 Routine 调到 **60 分钟一次**（相比 15 分钟直接砍掉 75% 开销）。

### 消耗对比

| 方案 | 防 5 分钟休眠 | `agy` 假死恢复 | 冻结 / 重启恢复 | 自愈 Routine 日耗 | 估算总日耗 |
|---|---|---|---|---|---|
| 每 5 分钟定时 Routine | 否（间隙照样冻结） | 5~30 分钟 | 5~30 分钟 | 极高 | 最高 |
| `bot-keepalive` + 15 分钟定时 | 是 | ≤ 15 分钟 | ≤ 15 分钟 | ~2.3M–3.1M / 天（96 次） | ~4.1M–4.9M+ / 天 |
| `bot-keepalive` + 本地守护 + 60 分钟定时 | 是 | **≤ 60 秒（0 Token）** | ≤ 60 分钟 | ~0.6M–0.8M / 天（24 次） | ~2.4M–2.6M / 天 |
| **`bot-keepalive` + 方案 A（本地守护 + `frps` Webhook）** | **是** | **≤ 60 秒（0 Token）** | **1~3 分钟** | **≈ 0 / 天（仅故障触发）** | **~1.8M / 天** *（干净主会话）* |

### 快速落地步骤

1. **云电脑内**：参考上方 `START_SCRIPT` 模板，同时幂等拉起业务 wrapper、`frpc` 和 `local-guard.sh`。
2. **Grok Bot 主会话**：新建名为 `keepalive-webhook-heal` 的 **Webhook 触发 Routine**（不要开定时），触发后执行 `check-and-heal.sh` 并在 `WAKE_PARENT` 时调用 `WakeParent`；去 Grok 桌面端复制 Webhook URL 和 Key（仅显示一次）。
3. **外网 `frps` VPS**：把 `frps-webhook-watchdog.sh` 放到 `/usr/local/bin/`，密钥写入 `chmod 600 /etc/grok-watchdog.env`，先带 `--dry-run` 试跑确认，再写入每分钟 `crontab`；验证无误后即可删掉旧的定时 Routine。

## License

MIT
