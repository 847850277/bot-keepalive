# bot-keepalive

方案 A 使用专用的 Grok Bot 空白主会话，全天运行，每轮在前台等待 46 分钟，然后主动交班。**不启动后台子代理**。
本机 guard 每 12 秒检查一次 wrapper、frpc 和可选的业务隧道，单次自愈限时 9 秒。
外网 VPS 每分钟通过 frps 读取 guard 的 `/health`。心跳释放或服务持续异常时，watchdog 按阈值触发 Webhook。
Routine 运行一次 `ensure`，需要主会话接管时调用 `WakeParent`。只有主会话进入下一轮 `wait` 后，watcher 心跳才会恢复。

## 1. 云电脑

两端使用 Linux 和 Python 3.8+ 标准库。云电脑需要 `/proc`，连接检测使用 iproute2 的 `ss`。
从 Bash 版切换时，先暂停旧 cron 和定时 Routine，停止旧 guard、wrapper 和 frpc，移出旧服务登记，保留一次性任务。
在仓库根目录执行下列命令，并将 [SKILL.md](skills/bot-keepalive/SKILL.md) 保存为 Grok Bot 技能。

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

在现有 frpc.toml 中追加转发，VPS 端用防火墙将 18765 端口限制为仅本机可访问。

```toml
[[proxies]]
name = "bot-health"
type = "tcp"
localIP = "127.0.0.1"
localPort = 8765
remotePort = 18765
```

## 2. 主会话和 Webhook Routine

在专用空白主会话启用 [bot-keepalive 技能](skills/bot-keepalive/SKILL.md)。启动或收到 `WakeParent` 后先执行一次 `ensure`。
维护中或已有健康 watcher 时静默退出。需要接管时在前台执行四轮，中途不发送消息或运行其他检查。

| 轮次 | 前台命令 | 结果 |
| --- | --- | --- |
| 1–3 | `python3 ~/.keepalive/keepalive.py wait --seconds 720` | 每次返回 `RUNNING` 后立即进入下一轮 |
| 4 | `python3 ~/.keepalive/keepalive.py wait --seconds 600 --release` | 释放心跳，返回 `DONE`，结束本回合 |

任一轮提前返回 `DONE` 都直接结束。本轮共等待 2760 秒，为 50 分钟回合上限留出约 4 分钟执行开销。不要开启第五轮。
在该主会话创建仅由 Webhook 触发的 Routine，保存以下接管指令。

> 执行一次 `python3 ~/.keepalive/keepalive.py ensure`，读取完整 JSON。若 `maintenance=true` 或 `action=NONE`，静默结束。
> 仅当 `action=WAKE_PARENT` 且 `watcher` 为 `missing` 或 `stale` 时，调用一次 `WakeParent`，向创建此 Routine 的主会话传递完整 JSON 并请求立即按 bot-keepalive 技能接管，复查后进入四轮前台等待。其他情况不发消息。

从 Routine 获取 URL 和 Bearer key，直接写入 VPS 配置。避免把密钥放在命令行、聊天或仓库中。

## 3. 外网 frps VPS

将 [watchdog.py](skills/bot-keepalive/scripts/watchdog.py) 安装到 `/usr/local/bin/watchdog.py`，权限 `0755`。
下方的 cron 使用 root 运行。在 VPS 上创建 `/root/.bot-watchdog.json`，权限必须是 `0600`。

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

也可用 `"mode": "ssh", "host": "127.0.0.1", "port": 2222` 替换前两项，仅验证 SSH banner。
SSH 无法检查业务和心跳。HTTP 模式会核验状态码与 JSON，收到维护信号后持续暂停。
以上全天配置连续失败 2 次才尝试唤醒，连续成功 3 次才重置本次故障的尝试次数。每次 POST 前持久化计数，超时和拒绝也占用额度。
全局冷却 900 秒，滚动 24 小时最多 45 次。单次故障尝试 3 次后熔断，持续故障每隔 6 小时允许再试一次，仍受冷却与预算限制。
401/403 立即熔断，需要修正密钥后执行 `--reset`。恢复和 `--reset` 都保留冷却和预算。
省略配置时，脚本默认连续失败 3 次、每日预算 6 次、普通熔断后不自动重试。
默认状态目录 `~/.local/state/bot-keepalive` 权限为 `0700`。状态损坏时停止发送，请保留并检查原记录。

## 4. 验证与切换

1. 云电脑运行 `python3 ~/.keepalive/keepalive.py ensure`，按技能接上 watcher。
   用 `python3 ~/.keepalive/keepalive.py status` 只读复查。启动期可见 `starting`。
2. 在 VPS 运行下列命令。健康时 GET 返回 200 且 `ok=true`，异常时返回 503。
   `--dry-run` 只探测并输出决策，不发 POST，不写状态或日志。

```sh
curl -i http://127.0.0.1:18765/health
/usr/local/bin/watchdog.py --config ~/.bot-watchdog.json --dry-run
```

确认输出 `dry-run up` 后，将 [全天巡检文件](skills/bot-keepalive/bot-keepalive.cron) 安装到 VPS 的
`/etc/cron.d/bot-keepalive`（root 所有，`0644`）。删除同一任务的旧定时条目，勿重复添加到用户 crontab。

```cron
CRON_TZ=Asia/Shanghai
TZ=Asia/Shanghai
* * * * * root /usr/local/bin/watchdog.py --config /root/.bot-watchdog.json --log >/dev/null
```

`--log` 仅在状态目录内向 `watchdog.log` 追加带时区的时间和非 `up` 结果，如 `debounce`、`HTTP 200`、`cooldown`。
日志只接受预设结果，不记录 URL、密钥或响应正文。单文件上限 64 KiB，保留一份 `watchdog.log.1`，权限均为 `0600`。
手动暂停或恢复时也可加 `--log`。验收交班要确认新 `wait` 已运行、心跳持续更新且 VPS 再次探测到 `up`。

## 5. 计划停机与恢复

- 先在 VPS 执行 `/usr/local/bin/watchdog.py --config ~/.bot-watchdog.json --pause`，再在云电脑执行
  `python3 ~/.keepalive/keepalive.py stop`。frpc 退出后，VPS 无法通过断开的链路识别计划停机。
- `stop` 写入维护标记，停止受管 wrapper、frpc 与 guard。独立 job 由任务所有者管理。
  此时 `ensure` 不拉起进程，`wait` 返回 DONE。若有 `stop_failed`，检查列出的进程。
- 云电脑执行 `python3 ~/.keepalive/keepalive.py resume`，恢复 watcher 并确认健康。
  再在 VPS 执行 `/usr/local/bin/watchdog.py --config ~/.bot-watchdog.json --resume`。
- 全天运行时省略 `quiet_hours` 和 `quiet_tz_offset`，VPS 仅保留每分钟探活，不设定时暂停或恢复。
  如需夜间休眠，云电脑仍支持 `"quiet_hours": ["00:00", "06:55"]` 与 `"quiet_tz_offset": 480`（UTC+8，含起点、不含终点）。
  维护信号会让 VPS 保持暂停。使用这一选项时需另行安排恢复，并避免与巡检在同一分钟执行。

在仓库根目录执行 `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v` 可运行全部离线回归。采用 [MIT 许可证](LICENSE)。
