# bot-keepalive

面向 Grok Bot 云电脑的 **7×24 无状态 Webhook 接力保活方案**（外网 frps VPS 探活 + 本机零 Token 自愈 + 无状态 46 分钟接力）。

- **零后台子代理、无需常驻主会话、不依赖 `WakeParent`**：每次由外网 VPS 触发 Webhook Routine，以全新的约 18K 固定上下文（零膨胀、命中缓存）执行一次 `ensure` 与 4 轮前台 `wait`（共 46 分钟），随后主动释放心跳并静默退出。
- **本机 0 Token 自愈**：`guard` 守护进程每 12 秒检查 `wrapper`、`frpc` 和可选业务隧道，单次自愈限时 9 秒，全程不消耗模型额度。
- **交班目标为 30–50 秒**。外网 VPS 每 20 秒通过 `frps` 探测 `/health`。第 46 分钟释放心跳后，连续 2 次探测失败即触发下一棒 Webhook（约 20–40 秒），为新 Routine 启动留出时间。实测云电脑闲置约 60–90 秒就可能休眠。
- **额度估算**。每棒约 47 分钟，全天约触发 31 次 Webhook。按每棒约 0.07 美元估算，约为 0.09 美元/小时、2.2 美元/天。

## 1. 云电脑

两端使用 Linux 和 Python 3.8+ 标准库。云电脑需要可读的 `/proc`（包括 `/proc/locks`），连接检测使用 iproute2 的 `ss`。
**已有 guard 和 VPS timer 的升级**只需在各自目标目录内用临时文件原子替换两个脚本，保留配置和状态，跳过首次安装与切换步骤。
下一轮 `ensure --local` 和 timer 即使用新版。当前 `wait` 可自然结束，旧 guard 的 HTTP 处理逻辑在其下次启动时更新，期间新版自愈进程会清除已失去持锁者的遗留心跳。
若只将 VPS 的旧 cron 迁移到 systemd，直接按第 3 节和第 4 节的 VPS 步骤操作，云电脑上的进程和当前 `wait` 保持运行。
仅首次从定时 Routine 迁移至 Webhook 接力时，先停用旧定时任务，停止旧 guard、wrapper 和 frpc，移出旧服务登记，保留一次性任务。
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
- `wait.lock` 用于单实例互斥，`watcher.lock` 每 5 秒原子更新。并发的第二个 `wait` 返回 `DONE`，不会写入或删除当前心跳。
  健康要求同一次启动、心跳在 `watcher_ttl` 内（示例 90 秒，默认 60 秒）且前台锁仍被持有。新心跳还核对持锁 PID 和单调时钟，兼容旧心跳。
- 不需要业务隧道回收时可省略 `tunnel`。下列阈值均可在 `tunnel` 内单独覆盖，时间单位为秒。
  - 只检查当前 wrapper 树内同 UID、唯一且日志匹配的叶进程。启动保护 `min_age=90`，首次观察断连后再等 `grace=90`。墙钟与单调时钟的相对偏移跳变至少 `vm_pause_threshold=5` 时，另保护 `vm_resume_grace=120`。保护期返回 `starting`，重连清零。
  - 保护期均结束后，当前断连段内累计 `failures=4` 次 `Failed before open`，或同一条 443 连接连续 `retrans_samples=3` 次达到 `retrans=6` 才回收。重传采样间隔至少 `sample_interval=10`，优先按日志中的隧道对端筛选，排除已识别的模型连接。缺少 `ss` 或日志不匹配时跳过回收。
  - `SIGTERM` 后等待 `term_timeout=2`（可设 1–3），必要时升级为 `SIGKILL`。回收后报告 `restarting`，给 wrapper `restart_grace=12` 等待重拉，期间保持 `ok=false`。剩余时间不足的本地检查会推迟回收。
- `tunnel.json` 跨轮保存观测结果，`status` 和 `/health` 只读。配置目录的 `audit.log` 仅记录状态变化、时钟跳变、回收和异常，权限 `0600`，默认 64 KiB，保留一份 `.1`，可用顶层 `audit_limit` 覆盖字节数。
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

- **46 分钟与 `--release`**。Grok Bot 单回合硬上限为 50 分钟，4 轮共等待 2760 秒（46 分钟），留出约 4 分钟执行与网络缓冲。第 4 轮结束时主动删除 `watcher.lock`，VPS 下次探测即可发现心跳缺失，无需等 `watcher_ttl` 到期。
- **为什么不用后台子代理或 `WakeParent`**：后台子代理会触发平台每 10 分钟一次的父会话唤醒，导致上下文快速滚雪球；而在无人值守场景下，`WakeParent` 唤醒主会话不可靠且主会话上下文仍会持续增长。无状态 Webhook Routine 每次都是约 18K 干净上下文，彻底消除膨胀与唤醒失败问题。
- 从 Routine 获取 POST URL 和 Bearer key，直接写入 VPS 配置。切勿把密钥留在命令行历史、聊天记录或仓库中。

## 3. 外网 frps VPS

VPS 需要 systemd。以 root 身份在仓库根目录安装 [watchdog.py](skills/bot-keepalive/scripts/watchdog.py)。

```sh
install -m 0755 skills/bot-keepalive/scripts/watchdog.py /usr/local/bin/watchdog.py
```

首次安装时创建 `/root/.bot-watchdog.json`，权限必须是 `0600`。升级时保留现有配置和状态文件，核对下方阈值即可。

```json
{
  "mode": "http",
  "probe_url": "http://127.0.0.1:18765/health",
  "webhook_url": "https://example.invalid/your-routine",
  "key": "REPLACE_ME",
  "fail_threshold": 2,
  "recovery_threshold": 3,
  "budget": 45,
  "cooldown": 900,
  "half_open": 3600
}
```

- 也可用 `"mode": "ssh", "host": "127.0.0.1", "port": 2222` 替换前两项，仅验证 SSH banner。SSH 模式无法检查业务和心跳；HTTP 模式会核验状态码与 JSON，收到维护信号后持续暂停。
- 连续失败 2 次触发下一棒，连续成功 3 次（约 60 秒）才清零本次故障的尝试次数。恢复后若状态未变化，健康探测跳过 `state.json` 写入。过期记录仍会清理，每次 POST 前仍会持久化计数并 `fsync`。
- 默认探测超时 5 秒，Webhook 请求超时 8 秒，systemd 限制每次执行为 15 秒。超时和拒绝同样占用额度。
- 持续探测失败且尚未确认恢复时（含 Webhook 返回 200），默认共尝试 `max_attempts=5` 次。每次从上一次预留 POST 计时，默认间隔 `retry_backoff=[120, 300, 900, 1800]` 秒。以首次发送为第 0 分钟，最早在第 **0、2、7、22、52** 分钟发送，实际取决于探测时刻和预算。确认恢复后，下一次接管沿用普通冷却 `cooldown=900` 秒。
- `retry_backoff` 必须为非空正整数秒数列表，超出长度时复用最后一项。显式列表优先。仅配置旧参数 `retry_cooldown` 时保留固定间隔及普通冷却上限。未设置这两个参数和 `max_attempts` 的 VPS 只需覆盖脚本即可启用默认五次阶梯退避。
- 达到尝试上限后熔断。推荐在 VPS 配置中设 `half_open=3600`，持续故障每小时允许一次半开试探，仍受普通冷却和滚动 24 小时预算限制（示例 45 次）。覆盖脚本会保留已有的 `half_open` 设置。
- HTTP 401/403 立即熔断，修正密钥后执行 `--reset` 解除。恢复与 `--reset` 均保留冷却和预算记录。
- 省略配置时，脚本默认连续失败 3 次、每日预算 6 次、普通熔断后不自动重试。默认状态目录 `~/.local/state/bot-keepalive` 权限为 `0700`。沿用原七字段 `state.json`（`0600`），无需迁移。状态文件损坏时会停止发送，请保留并排查原记录。

## 4. 验证与切换

1. 在云电脑运行 `python3 ~/.keepalive/keepalive.py ensure` 拉起本地 `wrapper`、`frpc` 和 `guard`，再用 `python3 ~/.keepalive/keepalive.py status` 只读复查（启动期可见 `starting`，此时尚未有 `watcher` 属正常）。
2. 在 VPS 验证穿透链路与探测逻辑（有健康 watcher 时 GET 返回 200 且 `ok=true`，无 watcher 或异常时返回 503；`--dry-run` 只探测并输出决策，不发 POST，不写状态或日志）：

```sh
curl -i http://127.0.0.1:18765/health
/usr/local/bin/watchdog.py --config /root/.bot-watchdog.json --dry-run
```

3. 在 VPS 上以 root 身份安装 [service](skills/bot-keepalive/bot-keepalive-watchdog.service) 和 [timer](skills/bot-keepalive/bot-keepalive-watchdog.timer)。启用 timer 前先移除旧 cron，并确认用户 crontab 中没有相同任务。只需启用 timer。

```sh
install -m 0644 skills/bot-keepalive/bot-keepalive-watchdog.service /etc/systemd/system/
install -m 0644 skills/bot-keepalive/bot-keepalive-watchdog.timer /etc/systemd/system/
systemctl daemon-reload
rm -f /etc/cron.d/bot-keepalive
systemctl enable --now bot-keepalive-watchdog.timer
systemctl list-timers bot-keepalive-watchdog.timer
```

4. 等待约 1 分钟后检查调度和探测结果。timer 在每分钟的 `:00`、`:20`、`:40` 触发，精度 1 秒，无随机延迟。

```sh
journalctl -u bot-keepalive-watchdog.service --since '1 minute ago' --no-pager
/usr/local/bin/watchdog.py --config /root/.bot-watchdog.json --dry-run
```

- 已有健康 watcher 时，预期输出 `dry-run up`，`watchdog.log` 无新增记录。连续 3 次健康探测后，状态目录内 `state.json` 的 `fail` 和 `attempts` 均为 0。
- 首次启动或第 46 分钟 `--release` 后，若无冷却、熔断和预算限制，预期约 20–40 秒内 VPS 发出 POST（日志依次出现 `debounce`、`HTTP 200`）。完整交班从释放心跳算到下一棒进入 `wait`，目标约 30–50 秒。实际耗时还取决于网络和 Routine 启动速度，验收时同时检查业务隧道是否保持连接。
- `--log` 仅在状态目录内向 `watchdog.log` 追加带时区的时间和非 `up` 结果（如 `debounce`、`HTTP 200`、`cooldown`），不记录 URL、密钥或响应正文。单文件上限 64 KiB，保留一份 `watchdog.log.1`，权限均为 `0600`。

## 5. 计划停机与恢复

- **停机**：先在 VPS 执行 `/usr/local/bin/watchdog.py --config /root/.bot-watchdog.json --pause --log`，再在云电脑执行 `python3 ~/.keepalive/keepalive.py stop`。`frpc` 退出后，VPS 无法通过断开的链路识别计划停机。
- `stop` 会写入维护标记，停止受管 `wrapper`、`frpc` 与 `guard`（独立 job 由任务所有者管理）。此时 `ensure` 不拉起进程，`wait` 返回 `DONE`。若输出包含 `stop_failed`，请检查列出的进程。
- **恢复**时在云电脑执行 `python3 ~/.keepalive/keepalive.py resume`，确认本地服务正常后，再在 VPS 执行 `/usr/local/bin/watchdog.py --config /root/.bot-watchdog.json --resume --log`。timer 恢复每 20 秒探测，满足触发条件后自动接棒。
- **可选夜间休眠**。全天运行时省略 `quiet_hours` 和 `quiet_tz_offset`。如需夜间休眠，云电脑仍支持 `"quiet_hours": ["00:00", "06:55"]` 与 `"quiet_tz_offset": 480`（UTC+8，含起点、不含终点）。维护信号会让 VPS 持续暂停探测，需在休眠时段结束后另行安排恢复。

在仓库根目录执行 `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v` 可运行全部离线回归测试。采用 [MIT 许可证](LICENSE)。
