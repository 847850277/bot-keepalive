# bot-keepalive

Grok Bot 云电脑由**无状态 Webhook Routine** 直接执行 46 分钟一棒的前台 `keepalive.py wait`（每次从约 `18K` 上下文冷起，**零主会话、零子代理、永远不膨胀**），结束时 `--release` 释放心跳，外网 VPS 2 分钟内自动触发下一棒（赶在 5 分钟休眠前无缝接力）。
本机 guard 每 12 秒检查一次 wrapper、frpc 和可选的业务隧道，单次自愈限时 9 秒。
外网 VPS 每分钟通过 frps 读取 guard 的 `/health`。两端巡检脚本本身不消耗模型额度。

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
  "tunnel": {
    "argv": ["agy", "remote-control", "serve"],
    "log": "/home/bot/.gemini/antigravity-cli/cli.log"
  }
}
```

- `service` 和 `frpc` 是前台进程的完整 argv，脚本负责分离启动。wrapper 只负责循环拉起业务子进程。
  参数需与 `/proc/PID/cmdline` 一致。frpc 到 `frps_port` 的连接失效后，重启间隔至少 60 秒。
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

## 2. 无状态 Webhook Routine（不需要主会话）

创建一个**仅由 Webhook 触发**的 Routine（不要定时、不要向聊天投递结果），指令如下：

> 每次被 Webhook 触发后按顺序静默执行（不起子代理、不调用 `WakeParent`、不输出废话）：
> 1. 执行 `python3 ~/.keepalive/keepalive.py ensure`；若 `maintenance=true` 或 `watcher=healthy`，立刻静默退出。
> 2. 前台连续执行 3 次 `python3 ~/.keepalive/keepalive.py wait`（`block_until_ms=760000`）；返回 `RUNNING` 立刻跑下一次，返回 `DONE` 立刻静默退出。
> 3. 第 4 次执行 `python3 ~/.keepalive/keepalive.py wait --seconds 600 --release`（`block_until_ms=640000`），结束后静默退出（释放心跳交给外网 VPS 2 分钟内接下一棒）。

从 Routine 获取 URL 和 Bearer key，直接写入 VPS 配置。避免把密钥放在命令行、聊天或仓库中。

## 3. 外网 frps VPS

将 [watchdog.py](skills/bot-keepalive/scripts/watchdog.py) 安装到 `/usr/local/bin/watchdog.py`，权限 `0755`。
用运行 cron 的账户创建 `~/.bot-watchdog.json`，权限必须是 `0600`。

```json
{
  "mode": "http",
  "probe_url": "http://127.0.0.1:18765/health",
  "webhook_url": "https://example.invalid/your-routine",
  "key": "REPLACE_ME",
  "fail_threshold": 2,
  "budget": 45
}
```

也可用 `"mode": "ssh", "host": "127.0.0.1", "port": 2222` 替换前两项，仅验证 SSH banner。
SSH 无法检查业务和心跳。HTTP 模式会核验状态码与 JSON，收到维护信号后持续暂停。
连续失败 3 次才尝试唤醒，连续成功 3 次才恢复。每次 POST 前持久化计数，超时和拒绝也占用额度。
全局冷却 900 秒，单次故障最多 3 次，滚动 24 小时最多 6 次。恢复和 `--reset` 都保留冷却和预算。
401/403 立即熔断，修正密钥后执行 `--reset`。普通熔断可配置 `"half_open": 21600` 每 6 小时重试。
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

确认输出 `dry-run up` 后，在 VPS 添加唯一一条 cron。

```cron
* * * * * /usr/local/bin/watchdog.py --config "$HOME/.bot-watchdog.json" >/dev/null
```

## 5. 计划停机与恢复

- 先在 VPS 执行 `/usr/local/bin/watchdog.py --config ~/.bot-watchdog.json --pause`，再在云电脑执行
  `python3 ~/.keepalive/keepalive.py stop`。frpc 退出后，VPS 无法通过断开的链路识别计划停机。
- `stop` 写入维护标记，停止受管 wrapper、frpc 与 guard。独立 job 由任务所有者管理。
  此时 `ensure` 不拉起进程，`wait` 返回 DONE。若有 `stop_failed`，检查列出的进程。
- 云电脑执行 `python3 ~/.keepalive/keepalive.py resume`，恢复 watcher 并确认健康。
  再在 VPS 执行 `/usr/local/bin/watchdog.py --config ~/.bot-watchdog.json --resume`。
- 可选自动夜间休眠：在云电脑 `config.json` 增加 `"quiet_hours": ["00:00", "06:55"]` 与 `"quiet_tz_offset": 480`（UTC+8），
  并在 VPS cron 配合 `59 23` 执行 `--pause`、`55 6` 执行 `--resume`（醒后 3 分钟内自动通过 Webhook 拉起云电脑）。

在仓库根目录执行 `python3 -m unittest discover -s tests -v` 可运行全部离线回归。采用 [MIT 许可证](LICENSE)。
