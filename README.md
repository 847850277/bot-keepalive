# bot-keepalive

面向 Grok Bot 云电脑的 **7×24 无状态 Webhook 接力保活方案**（外网 frps VPS 探活 + 本机零 Token 自愈 + 无状态 46 分钟接力）。

- **零后台子代理、无需常驻主会话、不依赖 `WakeParent`**：每次由外网 VPS 触发 Webhook Routine，以全新的约 18K 固定上下文（零膨胀、命中缓存）执行一次 `ensure` 与 4 轮前台 `wait`（共 46 分钟），随后主动释放心跳并静默退出。
- **本机 0 Token 自愈**：`guard` 守护进程每 12 秒检查 `wrapper`、`frpc` 和可选业务隧道，单次自愈限时 9 秒，全程不消耗模型额度。
- **约 2 分钟无缝交班**：外网 VPS 每分钟通过 `frps` 探测 `/health`。第 46 分钟心跳释放后，连续 2 次探测失败（约 2 分钟，远小于云电脑约 5 分钟闲置休眠阈值）即触发下一棒 Webhook，业务连接零中断。
- **极低额度消耗**：每天仅触发约 30 次 Webhook，单轮缓存命中约 0.01 美元，每 48 分钟一棒约 0.07 美元（约 0.09 美元/小时，7×24 全天约 2.1 美元），相比后台子代理轮询方案节省约 95% 额度。

## 1. 云电脑

两端使用 Linux 和 Python 3.8+ 标准库。云电脑需要 `/proc`，连接检测使用 iproute2 的 `ss`。
从旧版或定时 Routine 切换时，先停用旧 cron 和定时 Routine，停止旧 guard、wrapper 和 frpc，移出旧服务登记，保留一次性任务。
在仓库根目录执行下列命令（如需手动在聊天中接管，也可将 [SKILL.md](skills/bot-keepalive/SKILL.md) 保存为 Grok Bot 技能）：

```sh
install -d -m 700 ~/.keepalive ~/.keepalive/jobs
install -m 755 skills/bot-keepalive/scripts/keepalive.py ~/.keepalive/
```

将模板改为实际路径，保存为 `~/.keepalive/config.json`，权限设为 `0600`。
所有子命令都支持 `--config PATH`，状态文件与配置放在同一专用目录内。

```json
{
  "service": ["/bin/bash", "/home/bot/agy-wrapper.sh"],
  "frpc": ["/usr/local/bin/frpc", "-c", "/home/bot/frpc.toml"],
  "frps_port": 7000,
  "health_port": 8765,
  "watcher_ttl": 90,
  "tunnel": {
    "argv": ["agy", "remote-control", "serve"],
    "log": "/home/bot/.gemini/antigravity-cli/cli.log"
  }
}
```

- `service` 和 `frpc` 是前台进程的完整 argv，脚本负责分离启动。wrapper 只负责循环拉起业务子进程。
  参数需与 `/proc/PID/cmdline` 一致。frpc 到 `frps_port` 的连接失效后，重启间隔至少 60 秒。
- `/health` 每次请求都读取最新配置，本机自愈进程每次启动也会重读。建议在同一目录原子替换配置，保持权限为 `0600`。
  更改 `health_port` 需要重启 guard 重新绑定端口。正在运行的 `wait` 在本次命令结束前沿用启动时的配置。
- `wait.lock` 用于单实例互斥，`watcher.lock` 保存每 5 秒原子更新的心跳。并发的第二个 `wait` 返回 `DONE`，不会写入或删除当前心跳。
  同一次系统启动内，心跳年龄在 0 到 `watcher_ttl` 秒之间（含两端）为健康。示例使用 90 秒，省略时为 60 秒。
- 不需要业务隧道回收时删掉 `tunnel`。叶进程须在当前 wrapper 树内、同 UID、唯一且已启动 90 秒。
  日志中最后一段启动记录须匹配该 PID。连续 4 次连接失败，或断线且 443 端口重传达 6 次时才回收。
  缺少 `ss`、无法读日志或身份不明时返回 `unknown`，跳过回收。
- 一次性 job 在 `~/.keepalive/jobs/任务名` 中登记一行 `PID 绝对工作目录`。仅运行 job 时可省略 `service`。
  `wait` 只将已退出或有 `DONE`、`FAILED` 文件的 job 移入 `ended/`。服务崩溃时 watcher 继续等待。

在现有 `frpc.toml` 中追加健康检查转发，VPS 端用防火墙将 `18765` 端口限制为仅本机可访问：

```toml
[[proxies]]
name = "bot-health"
type = "tcp"
localIP = "127.0.0.1"
localPort = 8765
remotePort = 18765
```

## 2. Webhook Routine（无状态 46 分钟接力）

在 Grok Bot 中创建一个**仅由 Webhook 触发、不向用户聊天发送消息**的例行任务（Routine），使用以下指令：

> 每次被 Webhook 触发后按顺序静默执行（严禁启动子代理、严禁调用 `WakeParent`、严禁输出多余说明）：
> 1. 执行一次 `python3 ~/.keepalive/keepalive.py ensure` 读取 JSON；若 `maintenance=true` 或 `watcher=healthy`，立刻静默退出。
> 2. 前台连续执行 3 次 `python3 ~/.keepalive/keepalive.py wait`（`block_until_ms=760000`）：返回 `RUNNING` 立刻跑下一次，返回 `DONE` 立刻静默退出。
> 3. 第 4 次（最后一轮）执行 `python3 ~/.keepalive/keepalive.py wait --seconds 600 --release`（`block_until_ms=640000`），结束后立刻静默退出。

| 轮次 | 前台命令 | `block_until_ms` | 结果 |
| --- | --- | --- | --- |
| 1–3 | `python3 ~/.keepalive/keepalive.py wait`（默认 720 秒） | `760000` | 返回 `RUNNING` 立即进入下一轮；返回 `DONE` 立即静默退出 |
| 4 | `python3 ~/.keepalive/keepalive.py wait --seconds 600 --release` | `640000` | 释放心跳并返回 `DONE`，静默结束本棒，等待 VPS 接棒 |

- **为什么用 46 分钟 + `--release`**：Grok Bot 单回合硬上限为 50 分钟，4 轮共等待 2760 秒（46 分钟），留出约 4 分钟执行与网络缓冲；第 4 轮结束时主动删除 `watcher.lock`，VPS 在 2 分钟内即触发下一棒，避免云电脑触及 5 分钟闲置休眠。
- **为什么不用后台子代理或 `WakeParent`**：后台子代理会触发平台每 10 分钟一次的父会话唤醒，导致上下文快速滚雪球；而在无人值守场景下，`WakeParent` 唤醒主会话不可靠且主会话上下文仍会持续增长。无状态 Webhook Routine 每次都是约 18K 干净上下文，彻底消除膨胀与唤醒失败问题。
- 从 Routine 获取 POST URL 和 Bearer key，直接写入 VPS 配置。切勿把密钥留在命令行历史、聊天记录或仓库中。

## 3. 外网 frps VPS

将 [watchdog.py](skills/bot-keepalive/scripts/watchdog.py) 安装到 `/usr/local/bin/watchdog.py`，权限 `0755`。
下方的 cron 使用 root 运行。在 VPS 上创建 `/root/.bot-watchdog.json`，权限必须是 `0600`：

```json
{
  "mode": "http",
  "probe_url": "http://127.0.0.1:18765/health",
  "webhook_url": "https://example.invalid/your-routine",
  "key": "REPLACE_ME",
  "fail_threshold": 2,
  "budget": 45,
  "cooldown": 900,
  "half_open": 21600
}
```

- 也可用 `"mode": "ssh", "host": "127.0.0.1", "port": 2222` 替换前两项，仅验证 SSH banner。SSH 模式无法检查业务和心跳；HTTP 模式会核验状态码与 JSON，收到维护信号后持续暂停。
- 全天接力配置连续失败 2 次即触发下一棒，连续成功 3 次才重置本次故障计数。每次 POST 前先持久化计数并 `fsync`，超时和拒绝同样占用额度。
- 全局冷却 900 秒（15 分钟），滚动 24 小时最多 45 次（正常 7×24 接力约 30 次/天，预留约 15 次异常自愈余量）。单次故障尝试 3 次后熔断，持续故障每隔 6 小时允许半开试探一次，仍受冷却与预算限制。
- HTTP 401/403 立即熔断，修正密钥后执行 `--reset` 解除。恢复与 `--reset` 均保留冷却和预算记录。
- 省略配置时，脚本默认连续失败 3 次、每日预算 6 次、普通熔断后不自动重试。默认状态目录 `~/.local/state/bot-keepalive` 权限为 `0700`；状态文件损坏时会停止发送，请保留并排查原记录。

## 4. 验证与切换

1. 在云电脑运行 `python3 ~/.keepalive/keepalive.py ensure` 拉起本地 `wrapper`、`frpc` 和 `guard`，再用 `python3 ~/.keepalive/keepalive.py status` 只读复查（启动期可见 `starting`，此时尚未有 `watcher` 属正常）。
2. 在 VPS 验证穿透链路与探测逻辑（有健康 watcher 时 GET 返回 200 且 `ok=true`，无 watcher 或异常时返回 503；`--dry-run` 只探测并输出决策，不发 POST，不写状态或日志）：

```sh
curl -i http://127.0.0.1:18765/health
/usr/local/bin/watchdog.py --config /root/.bot-watchdog.json --dry-run
```

3. 确认链路通畅后，将 [全天巡检文件](skills/bot-keepalive/bot-keepalive.cron) 安装到 VPS 的 `/etc/cron.d/bot-keepalive`（root 所有，`0644`）。删除同一任务的旧定时条目，勿重复添加到用户 crontab：

```cron
CRON_TZ=Asia/Shanghai
TZ=Asia/Shanghai
* * * * * root /usr/local/bin/watchdog.py --config /root/.bot-watchdog.json --log >/dev/null
```

- 启用 cron 后约 2 分钟内，VPS 会自动触发第一棒 Webhook（日志出现 `debounce` → `HTTP 200`）；云电脑随后进入 `keepalive.py wait`，`status` 变为全部 `healthy`（`ok: true`），VPS 探活恢复 `up`。
- 第 46 分钟 `--release` 释放后，观察约 2 分钟内 VPS 再次触发 `HTTP 200`、云电脑拉起下一棒新 `wait` 且业务隧道零断连，即完成全闭环验收。
- `--log` 仅在状态目录内向 `watchdog.log` 追加带时区的时间和非 `up` 结果（如 `debounce`、`HTTP 200`、`cooldown`），不记录 URL、密钥或响应正文。单文件上限 64 KiB，保留一份 `watchdog.log.1`，权限均为 `0600`。

## 5. 计划停机与恢复

- **停机**：先在 VPS 执行 `/usr/local/bin/watchdog.py --config /root/.bot-watchdog.json --pause --log`，再在云电脑执行 `python3 ~/.keepalive/keepalive.py stop`。`frpc` 退出后，VPS 无法通过断开的链路识别计划停机。
- `stop` 会写入维护标记，停止受管 `wrapper`、`frpc` 与 `guard`（独立 job 由任务所有者管理）。此时 `ensure` 不拉起进程，`wait` 返回 `DONE`。若输出包含 `stop_failed`，请检查列出的进程。
- **恢复**：云电脑执行 `python3 ~/.keepalive/keepalive.py resume`，确认本地服务正常后，再在 VPS 执行 `/usr/local/bin/watchdog.py --config /root/.bot-watchdog.json --resume --log`。约 2 分钟内 VPS cron 会自动触发下一棒 Webhook 接管保活，无需手动发消息。
- **可选夜间休眠**：全天运行时省略 `quiet_hours` 和 `quiet_tz_offset`，VPS 仅保留每分钟探活。如需夜间休眠，云电脑仍支持 `"quiet_hours": ["00:00", "06:55"]` 与 `"quiet_tz_offset": 480`（UTC+8，含起点、不含终点）；维护信号会让 VPS 保持暂停，使用该选项时需另行安排恢复并避免与巡检在同一分钟执行。

在仓库根目录执行 `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v` 可运行全部离线回归测试。采用 [MIT 许可证](LICENSE)。
