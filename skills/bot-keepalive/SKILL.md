---
name: bot-keepalive
description: 为 Grok Bot 云电脑上的常驻服务或一次性任务维持前台等待。用于启动 watcher、处理 WakeParent 和接力。
---

# 主会话

启动或收到 WakeParent 时执行一次
`python3 ~/.keepalive/keepalive.py ensure`，读取单行 JSON。

- `maintenance=true` 时结束，不启动 watcher，不自行 resume。
- 全机只留一个 watcher。心跳 healthy 时保留现有接力。
- 心跳 missing 或 stale 时，启动一个低推理强度的后台子代理。
  传入下方规则和用户指定的截止时间。未指定时不设总截止时间。
- 收到 RELAY 时立即启动下一棒，沿用原截止时间。
  上一棒保留的心跳仍可能有效，不能据此跳过接力。
- 收到 DONE 或达到截止时间时停止接力。按需简报，不贴历史日志。

# watcher 每棒规则

1. 以前台 Shell 执行 `python3 ~/.keepalive/keepalive.py wait`，
   设置 `block_until_ms=760000`。每次最多等待 720 秒。
   临近截止时用 `--seconds` 限制到剩余秒数。
2. 返回 RUNNING 就立即再等，每棒最多三次。期间不发消息。
3. 三次后仍在运行且未到截止时间，只回复 `RELAY`。
4. 返回 DONE 或到达截止时间，只回复 `DONE`。
   命令异常时向主会话报告一次错误，交由主会话检查。

不手工修改登记或心跳，不列目录。服务进程退出时继续等待。
