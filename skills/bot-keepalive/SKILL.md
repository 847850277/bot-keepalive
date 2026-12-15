---
name: bot-keepalive
description: Keep a Grok Bot cloud computer awake via a stateless 46-minute foreground wait cycle triggered by an external VPS Webhook (no subagent, no WakeParent).
---

# Stateless 46-minute keepalive leg

Run only in the foreground. Never spawn a subagent. Never call `WakeParent`. Do not send chat messages or commentary.

## Procedure
1. Run `python3 ~/.keepalive/keepalive.py ensure` once and read its single-line JSON.
2. If `maintenance=true` or `watcher=healthy`, exit silently immediately.
3. Rounds 1–3: run `python3 ~/.keepalive/keepalive.py wait` (`block_until_ms=760000`) once per round. On `RUNNING`, immediately run the next round. On `DONE`, exit silently immediately.
4. Round 4 (final round): run `python3 ~/.keepalive/keepalive.py wait --seconds 600 --release` (`block_until_ms=640000`) once, then exit silently immediately so the external VPS watchdog triggers the next leg. Never start a fifth wait.

Respect an earlier user deadline by shortening the final wait to the remaining seconds with `--release`. Never trigger the webhook yourself.
