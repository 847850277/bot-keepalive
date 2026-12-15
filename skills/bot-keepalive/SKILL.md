---
name: bot-keepalive
description: Keep a Grok Bot cloud computer awake via a stateless Webhook-triggered Routine relayed by an external VPS watchdog (~18K context forever, no subagent, no main-session bloat).
---

# Stateless Webhook Routine leg (recommended, ~18K forever)

Each Webhook trigger runs one fresh 46-minute leg directly in the Routine (no subagent, no `WakeParent`, no commentary):

1. Run `python3 ~/.keepalive/keepalive.py ensure` once and read its single-line JSON.
2. If `maintenance=true` or `watcher=healthy`, exit silently immediately.
3. Run `python3 ~/.keepalive/keepalive.py wait` in the foreground with `block_until_ms=760000` (720s) **3 times**:
   - On `RUNNING`, immediately start the next wait with zero commentary and no extra commands.
   - On `DONE` (e.g. `quiet_hours` or `stop`), exit silently immediately.
4. On the **4th (final) round**, run `python3 ~/.keepalive/keepalive.py wait --seconds 600 --release` with `block_until_ms=640000` (cleanly deletes `watcher.lock` on exit so the external VPS triggers the next fresh leg within ~2 minutes, before the 5-minute VM freeze).
5. Exit silently. Never spawn subagents, never call `WakeParent`, never run `ps`/`sleep`/`CheckSubagent`.
